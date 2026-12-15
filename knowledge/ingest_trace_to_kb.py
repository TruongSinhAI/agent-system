"""End-of-day knowledge-base writer.

Converts a day's successful task traces into reusable knowledge entries.

For every trace in the run window this script extracts:

* the task type / intent signature
* the exact prompt + tool sequence that was used
* wall-clock duration
* token cost
* retry and verification steps

Traces are then clustered by a stable ``pattern_signature`` hash so that a
busy day (~744 tasks) collapses into a small set (~20-40) of reusable
patterns.  One entry per *cluster* (never per task) is written to
``knowledge/entries/`` with the frontmatter:

    id, pattern_signature, task_type, canonical_solution,
    avg_duration_ms, avg_tokens, success_count, last_used, confidence

Usage (scheduler post-run hook)::

    python knowledge/ingest_trace_to_kb.py --date today --min-occurrences 2
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

LOG = logging.getLogger("kb.ingest_trace")

# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TRACES_DIR = REPO_ROOT / "traces"
DEFAULT_ENTRIES_DIR = REPO_ROOT / "knowledge" / "entries"
DEFAULT_MANIFEST = REPO_ROOT / "knowledge" / "ingest_manifest.jsonl"

SIGNATURE_HASH_LEN = 12
MAX_CANONICAL_STEPS = 24

# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

_TRUE = {"true", "1", "yes", "y", "ok", "success", "succeeded", "passed", "done"}
_FALSE = {"false", "0", "no", "n", "fail", "failed", "error", "skipped"}


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in _TRUE


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(float(text))
    except ValueError:
        digits = re.sub(r"[^0-9.\-]", "", text)
        try:
            return int(float(digits)) if digits else default
        except ValueError:
            return default


def _as_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return default
    try:
        return float(text)
    except ValueError:
        digits = re.sub(r"[^0-9.eE+\-]", "", text)
        try:
            return float(digits) if digits else default
        except ValueError:
            return default


def _slugify(text: str, limit: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].strip("-") or "pattern"


def _iso(date: _dt.date) -> str:
    return date.isoformat()


# --------------------------------------------------------------------------
# trace normalisation
# --------------------------------------------------------------------------

_INTENT_KEYS = ("intent", "task_type", "task_intent", "kind", "category", "action")
_PROMPT_KEYS = ("prompt", "instruction", "request", "user_prompt", "query", "input")
_TOOL_KEYS = ("tools", "tool_sequence", "tool_calls", "calls", "steps", "actions")
_DURATION_KEYS = ("duration_ms", "duration", "elapsed_ms", "latency_ms", "runtime_ms")
_TOKEN_KEYS = ("tokens", "token_cost", "total_tokens", "tokens_used", "token_count")
_RETRY_KEYS = ("retries", "retry_count", "attempts", "n_retries", "retry")
_VERIFY_KEYS = ("verification", "verify", "verifications", "checks", "validation")
_STATUS_KEYS = ("status", "result", "outcome", "state")
_ID_KEYS = ("task_id", "id", "trace_id", "run_id", "uuid")
_TS_KEYS = ("timestamp", "started_at", "created_at", "finished_at", "ended_at", "ts")


@dataclass
class Step:
    """One normalised tool invocation inside a trace."""

    tool: str
    arg_shape: str
    ok: bool = True

    def signature(self) -> str:
        return f"{self.tool}({self.arg_shape})" + ("" if self.ok else "!")


@dataclass
class Trace:
    """A single normalised task trace."""

    task_id: str
    date: _dt.date
    intent: str
    prompt: str
    steps: List[Step] = field(default_factory=list)
    duration_ms: int = 0
    tokens: int = 0
    retries: int = 0
    verifications: List[str] = field(default_factory=list)
    success: bool = True
    timestamp: str = ""

    @property
    def tool_sequence(self) -> List[str]:
        return [s.signature() for s in self.steps]


def _pick(record: Dict[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] not in (None, "", [], {}):
            return record[key]
    # tolerate nested "meta"/"metrics"/"usage" envelopes
    for env in ("meta", "metrics", "usage", "trace", "data"):
        sub = record.get(env)
        if isinstance(sub, dict):
            for key in keys:
                if key in sub and sub[key] not in (None, "", [], {}):
                   