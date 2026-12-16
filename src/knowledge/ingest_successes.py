```python
"""Nightly knowledge-base bootstrapper + planner wiring.

Mines the ~360/day *successful* tasks from the task ledger and distills each
one into a reusable "recipe" stored as JSONL at ``knowledge/recipes.jsonl``.

For every mined task we extract:

  (a) ``task_type``      - normalized task type / intent
  (b) ``plan_steps``     - the winning tool-call sequence / plan
  (c) ``params``         - parameters that produced the best result
  (d) ``recipe``         - a one-line human readable summary

Schema (one JSON object per line)::

    {
      "id":             "rcp_01HZ...",
      "task_signature": "sha1:9f2c...",            # dedup key
      "task_type":      "file.rename_batch",       # normalized intent
      "plan_steps":     [{"tool": "glob", "args": {...}}, ...],
      "tools_used":     ["glob", "read", "write"],
      "params":         {"root": ".", "dry_run": false},
      "duration_ms":    1842,
      "token_cost":     3120,
      "verified_at":    "2024-05-11T02:00:00Z",
      "hit_count":      7,
      "recipe":         "Batch-rename via glob->read->write with dry_run=false"
    }

Deduplication is by ``task_signature``: a candidate whose embedding similarity
to an existing entry is ``> 0.85`` collapses into that entry and increments
``hit_count`` (the incumbent's plan/params are refreshed only when the
candidate is at least as recent and strictly cheaper, so the KB keeps the
*winning* parameters).

The KB is wired into the planner prompt: ``PlannerKBHook`` injects the top-3
highest ``hit_count`` recipes whose signature matches the incoming task before
execution.

Success-trace distiller
-----------------------

On top of the nightly pass, ``SuccessTraceDistiller`` runs *incrementally*: it
buffers completed task traces and flushes every ``DISTILL_BATCH_SIZE`` (25)
traces into the same knowledge base. Each trace contributes

    (task_type, input_signature, tool_sequence, prompt_variant,
     duration_ms, token_cost)

and is folded into a KB entry keyed by ``hash(task_type + input_signature)``::

    {
      "key": "sha1:4b1c...",
      "value": {
        "winning_tool_sequence": ["glob", "read", "write"],
        "avg_duration_ms": 1842.0,
        "avg_tokens": 3120.0,
        "confidence": 0.87,
        "sample_count": 7,
        "status": "confirmed",
        "prompt_variant": "v3-terse"
      }
    }

A trace whose key has never been seen is stored as a ``candidate``; it is
promoted to ``confirmed`` once ``sample_count >= CONFIRM_THRESHOLD`` (3).
The KB is capped at ``KB_MAX_ENTRIES`` (5,000) entries; overflow evicts the
lowest ``sample_count`` first, breaking ties by least-recently-used.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_KB_PATH = Path(os.environ.get("RECIPE_KB_PATH", "knowledge/recipes.jsonl"))
DEFAULT_LEDGER_PATH = Path(os.environ.get("TASK_LEDGER_PATH", "logs/tasks.jsonl"))
SIMILARITY_THRESHOLD = float(os.environ.get("RECIPE_SIM_THRESHOLD", "0.85"))
TOP_K_INJECTION = int(os.environ.get("RECIPE_TOP_K", "3"))
EMBEDDING_DIM = int(os.environ.get("RECIPE_EMBED_DIM", "256"))
NIGHTLY_WINDOW_HOURS = int(os.environ.get("RECIPE_WINDOW_HOURS", "24"))

# --- success-trace distiller ------------------------------------------------ #

DISTILL_BATCH_SIZE = int(os.environ.get("RECIPE_DISTILL_BATCH", "25"))
CONFIRM_THRESHOLD = int(os.environ.get("RECIPE_CONFIRM_AT", "3"))
KB_MAX_ENTRIES = int(os.environ.get("RECIPE_KB_MAX", "5000"))

STATUS_CANDIDATE = "candidate"
STATUS_CONFIRMED = "confirmed"

SCHEMA_VERSION = 1

REQUIRED_FIELDS = (
    "id",
    "task_signature",
    "task_type",
    "plan_steps",
    "tools_used",
    "params",
    "duration_ms",
    "token_cost",
    "verified_at",
    "hit_count",
)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stable_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _flatten(obj: Any, prefix: str = "", out: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = out if out is not None else {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _flatten(v, f"{prefix}[{i}]", out)
    else:
        out[prefix] = obj
    return out


def _redact(params: Dict[str, Any]) -> Dict[str, Any]:
    """Strip obviously secret-bearing parameters before persisting."""
    secret_bits = ("key", "token", "secret", "password", "credential", "auth")
    clean: Dict[str, Any] = {}
    for k, v in params.items():
        if any(b in k.lower() for b in secret_bits):