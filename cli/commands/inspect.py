"""`system inspect` — read the task log and report on what the system actually did.

Usage
-----
    system inspect [--last 7d] [--by-type] [--slowest N] [--retries] [--json]

The command reads a JSONL task log (one task per line) and prints five sections:

    1. task counts and success rate per task_type
    2. p50 / p95 / max duration per task_type
    3. the N slowest tasks with their tool traces
    4. retry and fallback counts per task
    5. knowledge-base hit rate (how many tasks consulted an entry)

Output is a fixed-width table by default; ``--json`` emits the same data as a
single machine-readable object for scripting.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_LOG_PATH = "tasks.jsonl"
DEFAULT_SLOWEST = 10
SUCCESS_STATUSES = {"success", "ok", "completed", "done", "succeeded"}
FAILURE_STATUSES = {"failure", "failed", "error", "timeout", "cancelled", "canceled"}

# Fixed-width table geometry.
W_TYPE = 24
W_TASK = 22
W_NUM = 9
W_PCT = 9
W_DUR = 12
W_TRACE = 46


# --------------------------------------------------------------------------- #
# time window
# --------------------------------------------------------------------------- #
def parse_window(spec: Optional[str]) -> Optional[timedelta]:
    """Parse ``7d`` / ``24h`` / ``30m`` / ``90s`` / ``2w`` into a timedelta."""
    if not spec:
        return None
    text = str(spec).strip().lower()
    if not text:
        return None
    if text[-1] in "wtdhms":
        unit, amount = text[-1], text[:-1]
    else:
        unit, amount = "s", text
    try:
        value = float(amount)
    except ValueError:
        raise SystemExit(f"system inspect: bad --last value {spec!r}")
    scale = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
    return timedelta(seconds=value * scale)


def parse_timestamp(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# log loading / normalisation
# --------------------------------------------------------------------------- #
def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tool_names(trace: Any) -> List[str]:
    names: List[str] = []
    if not isinstance(trace, (list, tuple)):
        if isinstance(trace, str) and trace:
            return [trace]
        return names
    for item in trace:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict):
            name = item.get("tool") or item.get("name") or item.get("step")
            if name:
                names.append(str(name))
    return names


def _kb_entries(record: Dict[str, Any]) -> List[str]:
    for key in ("kb_entries", "knowledge_base", "kb", "kb_hits", "entries"):
        value = record.get(key)
        if isinstance(value, (list, tuple)):
            return [str(v) for v in value]
        if isinstance(value, int):
            return ["hit"] * value if value else []
        if isinstance(value, bool):
            return ["hit"] if value else []
    return []


def normalise(raw: Dict[str, Any]) -> Dict[str, Any]:
    started = parse_timestamp(raw.get("started_at") or raw.get("start"))
    finished = parse_timestamp(raw.get("finished_at") or raw.get("end"))
    duration = raw.get("duration_ms")
    if duration is None and started and finished:
        duration = (finished - started).total_seconds() * 1000.0
    status = str(raw.get("status") or raw.get("result") or "").lower()
    if status in SUCCESS_STATUSES:
        ok = True
    elif status in FAILURE_STATUSES:
        ok = False
    else:
        ok = raw.get("ok") is True or raw.get("success") is True
    return {
        "task_id": str(raw.get("task_id") or raw.get("id") or "-"),
        "task_type": str(raw.get("task_type") or raw.get("type") or "unknown"),
        "duration_ms": float(duration)