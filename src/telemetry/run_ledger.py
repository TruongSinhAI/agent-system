"""
Per-task run ledger.

Appends one structured JSON record to `data/ledger.jsonl` on every task
completion (success *or* failure), and exposes three helpers:

    record(run)                  -> dict   append one normalized run record
    query(filters)               -> list   filter existing records
    aggregate(by='task_type')    -> dict   count, p50/p95 latency, mean tokens, retry rate

The ledger is wired into the task executor's `finally` block so that both the
success and the failure paths are captured exactly once per task.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

LEDGER_PATH = Path(os.environ.get("LEDGER_PATH", "data/ledger.jsonl"))
LEDGER_LOCK = threading.Lock()

SCHEMA_FIELDS: Sequence[str] = (
    "task_id",
    "ts",
    "task_type",
    "agent",
    "tool_calls",
    "tokens_in",
    "tokens_out",
    "latency_ms",
    "retry_count",
    "success",
    "error_class",
)

# Canonical error taxonomy used when a task fails.
ERROR_CLASSES = (
    "tool_error",
    "timeout",
    "validation",
    "rate_limit",
    "auth",
    "model",
    "cancelled",
    "unknown",
)


# --------------------------------------------------------------------------
# Normalization helpers
# --------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "ok", "success"}
    return bool(value)


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _normalize_error_class(value: Any, success: bool) -> Optional[str]:
    if success:
        return None
    if value is None:
        return "unknown"
    text = str(value).strip().lower().replace(" ", "_").replace("-", "_")
    if text in ERROR_CLASSES:
        return text
    return "unknown"


def normalize(run: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce an arbitrary run dict into the ledger schema."""
    run = dict(run or {})
    success = _as_bool(run.get("success"), default=True)

    latency_ms = run.get("latency_ms")
    if latency_ms is None:
        started = run.get("_started_at")
        latency_ms = (
            (time.monotonic() - float(started)) * 1000.0
            if started is not None
            else 0.0
        )

    return {
        "task_id": str(run.get("task_id") or uuid.uuid4()),
        "ts": run.get("ts") or _now_iso(),
        "task_type": str(run.get("task_type") or "unknown"),
        "agent": str(run.get("agent") or "unknown"),
        "tool_calls": _as_list(run.get("tool_calls")),
        "tokens_in": _as_int(run.get("tokens_in")),
        "tokens_out": _as_int(run.get("tokens_out")),
        "latency_ms": round(float(latency_ms), 3),
        "retry_count": _as_int(run.get("retry_count")),
        "success": success,
        "error_class": _normalize_error_class(run.get("error_class"), success),
    }


# --------------------------------------------------------------------------
# record()
# --------------------------------------------------------------------------

def record(run: Dict[str, Any]) -> Dict[str, Any]:
    """Append one structured run record to the ledger and return it."""
    entry = normalize(run)
    line = json.dumps(entry, separators=(",", ":"), sort_keys=False)

    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER_LOCK:
        with LEDGER_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    return entry


# --------------------------------------------------------------------------
# query()
# --------------------------------------------------------------------------

def _read_all() -> List[Dict[str, Any]]:
    if not LEDGER_PATH.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with LEDGER_PATH.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                # Tolerate a torn final line rather than losing the ledger.
                continue
    return rows


def _match(row: Dict[str, Any], key: str, want: Any) -> bool:
    if key in ("since", "until"):
        return True  # handled separately
    got = row.get(key)
    if isinstance(want, (list, tuple, set)):
        return got in set(want)
    if isinstance(want, bool):
        return bool(got) is want
    if got is None:
        return False
    if isinstance(got, str):
        return got.lower() == str(want).lower()
    return got == want


def query(filters: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Return ledger records matching all supplied filters.

    Supported keys: any schema field (task_id, task_type, agent, success,
    error_class, ...) plus `since` / `until` ISO-8601 timestamps.
    """
    filters = dict(filters or {})
    since = filters.pop("since", None)
    until = filters.pop("until", None)

    out: List[Dict[str, Any]] = []
    for row in _read_all():
        ts = row.get("ts") or ""
        if since is not None and ts < str(since):
            continue
        if until is not None and ts > str(until):
            continue
        if all(_match(row, k, v) for k, v in filters.items()):
            out.append(row)
    return out


# --------------------------------------------------------------------------
# aggregate()
# --------------------------------------------------------------------------

def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def aggregate(
    by: str = "task_type",
    filters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Group ledger records by `by` and summarise each group.

    Returns {group: {count, p50_latency_ms, p95_latency_ms,
                     mean_tokens_in, mean_tokens_out, mean_tokens,
                     retry_rate, failures}}.
    """
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
