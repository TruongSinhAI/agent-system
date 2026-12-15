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
            clean[k] = "<redacted>"
        elif isinstance(v, (dict, list, str, int, float, bool)) or v is None:
            clean[k] = v
        else:
            clean[k] = str(v)
    return clean


def _atomic_write_lines(path: Path, lines: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".recipes.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
            if lines:
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _atomic_append(path: Path, lines: Sequence[str]) -> None:
    if not lines:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(line if line.endswith("\n") else line + "\n")
        fh.flush()
        os.fsync(fh.fileno())


# --------------------------------------------------------------------------- #
# Embeddings
# --------------------------------------------------------------------------- #

class Embedder:
    """Pluggable text embedder.

    Production deployments should inject a real model (see ``make_openai_embedder``).
    The default is a deterministic hashed bag-of-ngrams vector, which is good
    enough for near-duplicate detection over short, highly structured task
    signatures and requires no network access.
    """

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self.dim = dim

    @staticmethod
    def _tokens(text: str) -> List[str]:
        return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if t]

    def embed(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        toks = self._tokens(text)
        if not toks:
            return vec
        grams = list(toks)
        grams += ["_".join(toks[i:i + 2]) for i in range(len(toks) - 1)]
        grams += ["_".join(toks[i:i + 3]) for i in range(len(toks) - 2)]
        for g in grams:
            h = int(_stable_hash(g), 16)
            idx = h % self.dim
            sign = 1.0 if (h >> 8) & 1 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]

    def embed_many(self, texts: Sequence[str]) -> List[List[float]]:
        return [self.embed(t) for t