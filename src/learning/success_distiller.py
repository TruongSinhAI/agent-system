from __future__ import annotations

"""
success_distiller.py

Post-task 'Success Distiller' hook.

Runs after every task classified as SUCCESSFUL. Harvests the execution trace,
embeds the task signature, and either:

  * inserts a new candidate entry into knowledge_base/entries.jsonl, or
  * deduplicates against an existing entry (cosine similarity > 0.92) and
    increments that entry's `use_count` and `confidence` instead.

Entry schema:
    {
      "id":                  str,
      "task_type":           str,
      "signature_embedding": list[float],
      "strategy":            str,
      "tool_sequence":       list[str],
      "preconditions":       dict,
      "observed_metrics":    dict,
      "confidence":          float,
      "created_at":          str (ISO-8601 UTC),
      "source_task_id":      str
    }

(+ bookkeeping fields: `signature`, `use_count`, `last_seen_at`, `schema_version`)

Wired into the task lifecycle as:

    on_task_complete(task, result)

It is NON-BLOCKING: the call returns immediately after enqueuing the harvest
job on a single background worker. Any failure inside harvesting is logged and
swallowed — harvesting can never fail the task that produced it.

Nightly batch distillation
--------------------------

In addition to the per-task hook, this module exposes `distill_successes()`, a
batch job that runs nightly (hour=2) over the day's successful task traces
(~602 traces on a typical day) and emits structured knowledge entries:

    {
      "intent":           str,
      "canonical_plan":   list[str],
      "tools":            list[str],
      "avg_latency_ms":   float,
      "avg_tokens":       float,
      "sample_trace_id":  str,
      "confidence":       float
    }

Per task the harvester extracts: intent cluster, tool/API sequence used, the
parameters that worked, latency, token cost, and whether the trace was
retry-free. Traces are clustered by intent similarity (embedding cosine >
0.85); within each cluster the shortest/cheapest trace is kept as the
canonical plan. At most 20 new entries are written per night, and clusters are
deduplicated against existing KB entries by intent hash.

Wired into the scheduler as:

    scheduler.add_job(distill_successes, 'cron', hour=2)
"""

import atexit
import hashlib
import json
import logging
import math
import os
import queue
import re
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger("success_distiller")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_PATH = Path(os.environ.get("SUCCESS_DISTILLER_KB_PATH", "knowledge_base/entries.jsonl"))
EMBEDDING_DIM = int(os.environ.get("SUCCESS_DISTILLER_EMBED_DIM", "256"))
SIMILARITY_THRESHOLD = float(os.environ.get("SUCCESS_DISTILLER_SIM_THRESHOLD", "0.92"))
BASE_CONFIDENCE = float(os.environ.get("SUCCESS_DISTILLER_BASE_CONFIDENCE", "0.55"))
CONFIDENCE_CEILING = float(os.environ.get("SUCCESS_DISTILLER_CONFIDENCE_CEILING", "0.99"))
CONFIDENCE_STEP = float(os.environ.get("SUCCESS_DISTILLER_CONFIDENCE_STEP", "0.03"))

# Nightly batch distillation knobs.
NIGHTLY_CLUSTER_THRESHOLD = float(os.environ.get("SUCCESS_DISTILLER_NIGHTLY_SIM_THRESHOLD", "0.85"))
NIGHTLY_MAX_ENTRIES = int(os.environ.get("SUCCESS_DISTILLER_NIGHTLY_MAX_ENTRIES", "20"))
NIGHTLY_CRON_HOUR = int(os.environ.get("SUCCESS_DISTILLER_NIGHTLY_CRON_HOUR", "2"))
TRACES_DIR = Path(os.environ.get("SUCCESS_DISTILLER_TRACES_DIR", "traces"))

SCHEMA_VERSION = 2

# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

_WS_RE = re.compile(r"\s+")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _stable_hash(*parts: Any) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(str(part).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


def _normalize(text: str) -> str:
    return _WS_RE.sub(" ", (text or "").strip().lower())


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def _embed(text: str, dim: int = EMBEDDING_DIM) -> List[float]:
    """Deterministic stand-in embedding.

    A real deployment swaps this for the model-backed embedder; the contract is
    only that similar text yields high cosine similarity.
    """
    vec = [0.0] * dim
    tokens = _normalize(text).split(" ")
    for tok in tokens:
        idx = int(_stable_hash(tok) [:8], 16) % dim
        vec[idx] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _atomic_write_jsonl(path: Path, lines: Iterable[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".entries-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line.rstrip("\n") + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Knowledge base access
# --------------------------------------------------------------------------- #

def _read_kb(path: Path = KB_PATH) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    entries: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                entries.append(json.loads(raw))
            except json.JSONDecodeError:
                log.warning("skipping corrupt KB line %d in %s", lineno, path)
    return entries


def _append_kb(new_entries: Sequence[Mapping[str, Any]], path: Path = KB_PATH) -> None:
    if not new_entries:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for entry in new_entries:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")


# --------------------------------------------------------------------------- #
# Trace harvesting (per-task hook)
# --------------------------------------------------------------------------- #

def harvest_trace(task: Mapping[str, Any], result: Mapping[str, Any]) -> Dict[str, Any]:
    """Build a candidate knowledge entry from a single successful task."""
    task_type = str(task.get("task_type") or task.get("intent") or "unknown")
    signature = _normalize(f"{task_type