"""Knowledge-base ingestion pipeline.

Writes exactly one knowledge entry per completed task into ``kb/entries/*.json``
(one JSON document per task, named ``<task_id>.json``).

Entry schema::

    {
      "task_id": str,
      "intent": str,
      "tool_sequence": [str, ...],
      "args_hash": str,
      "duration_ms": int,
      "tokens": int,
      "retries": int,
      "outcome": "success" | "error" | "timeout" | "cancelled",
      "timestamp": str  # ISO-8601, UTC
    }

Usage::

    python -m src.kb.ingest --tail          # backfill from the existing run log
    python -m src.kb.ingest --tail --days 30 --seed-successes

Wiring into the task executor (always runs, even on exception)::

    from src.kb.ingest import ingest_trace

    try:
        result = run(task)
    except BaseException as exc:
        ingest_trace(task, outcome="error", error=exc)
        raise
    else:
        ingest_trace(task, outcome="success", result=result)
    finally:
        ingest_trace(task)  # idempotent: no-op if the task was already recorded
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
KB_DIR = REPO_ROOT / "kb"
ENTRIES_DIR = KB_DIR / "entries"
RUN_LOG = REPO_ROOT / "logs" / "runs.jsonl"

SCHEMA_FIELDS: Sequence[str] = (
    "task_id",
    "intent",
    "tool_sequence",
    "args_hash",
    "duration_ms",
    "tokens",
    "retries",
    "outcome",
    "timestamp",
)

VALID_OUTCOMES = frozenset({"success", "error", "timeout", "cancelled"})


# --------------------------------------------------------------------------- #
# Entry construction
# --------------------------------------------------------------------------- #
@dataclass
class Trace:
    """Normalised view of a completed task run."""

    task_id: str
    intent: str = ""
    tool_sequence: List[str] = field(default_factory=list)
    args: Any = None
    duration_ms: int = 0
    tokens: int = 0
    retries: int = 0
    outcome: str = "success"
    timestamp: Optional[str] = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "Trace":
        return cls(
            task_id=str(raw["task_id"]),
            intent=str(raw.get("intent", "")),
            tool_sequence=[str(t) for t in raw.get("tool_sequence", []) or []],
            args=raw.get("args"),
            duration_ms=int(raw.get("duration_ms", 0) or 0),
            tokens=int(raw.get("tokens", 0) or 0),
            retries=int(raw.get("retries", 0) or 0),
            outcome=str(raw.get("outcome", "success")),
            timestamp=raw.get("timestamp"),
        )


def _hash_args(args: Any) -> str:
    """Stable content hash of a task's arguments."""
    try:
        blob = json.dumps(args, sort_keys=True, default=str).encode("utf-8")
    except (TypeError, ValueError):
        blob = repr(args).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def build_entry(trace: Trace) -> Dict[str, Any]:
    outcome = trace.outcome if trace.outcome in VALID_OUTCOMES else "error"
    return {
        "task_id": trace.task_id,
        "intent": trace.intent,
        "tool_sequence": list(trace.tool_sequence),
        "args_hash": _hash_args(trace.args),
        "duration_ms": int(trace.duration_ms),
        "tokens": int(trace.tokens),
        "retries": int(trace.retries),
        "outcome": outcome,
        "timestamp": trace.timestamp or _now(),
    }


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def entry_path(task_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in task_id)
    return ENTRIES_DIR / f"{safe}.json"


def _atomic_write(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_entry(entry: Mapping[str, Any], *, overwrite: bool = False) -> Path:
    path = entry_path(str(entry["task_id"]))
    if path.exists() and not overwrite:
        return path
    _atomic_write(path, entry)
    return path


def ingest_trace(
    task: Any,
    *,
    outcome: Optional[str] = None,
    error: Optional[BaseException] = None,
    result: Any = None,
    overwrite: bool = False,
) -> Optional[Path]:
    """Finally-block hook: append one knowledge entry for a completed task.

    Idempotent per ``task_id`` unless ``overwrite`` is set, so it is safe to
    call from both the ``else`` and ``finally`` branches.
    """
    raw = task if isinstance(task, Mapping) else getattr(task, "to_dict", lambda: {})()
    if not isinstance(raw, Mapping) or not raw.get("task_id"):
        return None

    trace = Trace.from_mapping(raw)
    if outcome:
        trace.outcome = outcome
    elif error is not None:
        trace.outcome = "timeout" if isinstance(error, TimeoutError) else "error"
    if not trace.timestamp:
        trace.timestamp = _now()
    if not trace.intent:
        trace.intent = str(raw.get("name", raw.get("task_id")))
    if not trace.tool_sequence:
        trace.tool_sequence = [str(t) for t in raw.get("tools", []) or []]
    if not trace.duration_ms and raw.get("duration_ms"):
        trace.duration_ms = int(raw["duration_ms"])
    if not trace.tokens and isinstance(result, Mapping):
        trace.tokens = int(result.get("tokens", 0) or 0)

    return write_entry(build_entry(trace), overwrite=overwrite)


# --------------------------------------------------------------------------- #
# Backfill from the run log
# --------------------------------------------------------------------------- #
def _read_jsonl(path