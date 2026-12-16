"""Soft-failure telemetry.

Detects and records "near-misses": situations where a task ultimately
succeeds but only after some recovery, coercion, or degradation.  Events are
appended to ``data/telemetry/soft_failures.jsonl`` and can be aggregated by
kind via :func:`get_soft_failure_rate`.

Kinds
-----
retry              a retry loop iteration was required before success
fallback_path      a secondary code path produced the result
empty_output       an empty result was accepted / synthesised
timeout_recovered  an operation timed out and was retried successfully
low_confidence     a result below the confidence threshold was accepted
schema_coercion    output validation had to coerce types/shapes
manual_override    a human (or operator hook) overrode the automatic result

Guard
-----
If any single kind exceeds ``SOFT_FAILURE_RATE_THRESHOLD`` (0.15) over the
trailing ``ALERT_WINDOW_DAYS`` (7) days, a warning line is appended to
``data/telemetry/alerts.log`` (de-duplicated per kind per day).
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

TELEMETRY_DIR = Path(os.environ.get("TELEMETRY_DIR", "data/telemetry"))
SOFT_FAILURES_FILE = TELEMETRY_DIR / "soft_failures.jsonl"
ALERTS_FILE = TELEMETRY_DIR / "alerts.log"

SOFT_FAILURE_RATE_THRESHOLD = 0.15
ALERT_WINDOW_DAYS = 7

SOFT_FAILURE_KINDS = frozenset(
    {
        "retry",
        "fallback_path",
        "empty_output",
        "timeout_recovered",
        "low_confidence",
        "schema_coercion",
        "manual_override",
    }
)

_LOCK = threading.RLock()
_ALERTED: Dict[str, str] = {}  # kind -> last alerted date (in-process memo)


# --------------------------------------------------------------------------
# Low-level persistence
# --------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_dir() -> None:
    TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    _ensure_dir()
    line = json.dumps(record, sort_keys=True, default=str)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())


def _append_line(path: Path, line: str) -> None:
    _ensure_dir()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n"))
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------


def record_soft_failure(
    task_id: str,
    kind: str,
    detail: str = "",
    *,
    attempt: Optional[int] = None,
    confidence: Optional[float] = None,
    duration_ms: Optional[float] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Record one soft-failure (near-miss) event.

    Parameters
    ----------
    task_id:
        Identifier of the task that experienced the near-miss.
    kind:
        One of :data:`SOFT_FAILURE_KINDS`.
    detail:
        Free-form human readable description of what happened.
    attempt:
        Optional 1-based attempt number that triggered the event.
    confidence:
        Optional confidence score associated with the result.
    duration_ms:
        Optional elapsed milliseconds for the recovered operation.
    extra:
        Optional additional JSON-serialisable context.

    Returns
    -------
    dict
        The persisted record.
    """
    if kind not in SOFT_FAILURE_KINDS:
        raise ValueError(
            f"unknown soft-failure kind {kind!r}; expected one of {sorted(SOFT_FAILURE_KINDS)}"
        )
    if not task_id:
        raise ValueError("task_id is required")

    record: Dict[str, Any] = {
        "event_id": uuid.uuid4().hex,
        "ts": _iso(_utcnow()),
        "task_id": str(task_id),
        "kind": kind,
        "detail": str(detail)[:2000],
        "final_status": "success",
    }
    if attempt is not None:
        record["attempt"] = int(attempt)
    if confidence is not None:
        record["confidence"] = float(confidence)
    if duration_ms is not None:
        record["duration_ms"] = float(duration_ms)
    if extra:
        record["extra"] = dict(extra)

    with _LOCK:
        _append_jsonl(SOFT_FAILURES_FILE, record)
        _maybe_alert(kind)

    return record


# --------------------------------------------------------------------------
# Reading / aggregation
# --------------------------------------------------------------------------


def _iter_events(since: Optional[datetime] = None) -> Iterator[Dict[str, Any]]:
    if not SOFT_FAILURES_FILE.exists():
        return
    with SOFT_FAILURES_FILE.open("r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue  # tolerate torn writes
            if since is not None:
                ts = event.get("ts")
                try:
                    parsed = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    continue
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                if parsed < since:
                    continue
            yield event


def get_soft_failure_rate(
    days: int = 7,
    *,
    total_tasks: Optional[Mapping[str, int]] = None,
) -> Dict[str, Any]:
    """Return soft-failure rates grouped by kind over the trailing *days* days.

    ``rate`` is events-per-task when ``total_tasks`` is supplied, otherwise
    events per day over the window (a normalised proxy usable for the guard).

    Returns a dict::

        {
          "window_days": 7,
          "since": "<iso8601>",
          "counts": {"retry": 3, ...},
          "rates": {"retry": 0.43, ...},
          "max_rate": 0.43,
          "breached_kinds": ["retry"],
          "threshold": 0.15,
        }
    """
    days = max(1, int(days))
    since = _utcnow() - timedelta(days=days)

    counts: Counter = Counter()
    per_day: Counter = Counter()
    for event in _iter_events(since):
        kind = event.get("kind")
        if kind not in SOFT_FAILURE_KINDS:
            continue
        counts[kind] += 1
        ts = str(event.get("ts", ""))[:10]
        per_day[(kind, ts)] += 1

    rates: Dict[str, float] = {}
    if total_tasks:
        denominator = sum(total_tasks.values()) or 1
        for kind in SOFT_FAILURE_KINDS:
            rates[kind] = round(counts.get(kind, 0) / denominator, 6)
    else:
        for kind in SOFT_FAILURE_KINDS:
            observed_days = len({d for (k, d) in per_day if k == kind}) or days
            rates[kind] = round(counts.get(kind, 0) / observed_days, 6)

    breached = [k for k, r in rates.items() if r > SOFT_FAILURE_RATE_THRESHOLD]

    return {
        "window_days": days,
        "since": _iso(since),
        "counts": {k: counts.get(k, 0) for k in SOFT_FAILURE_KINDS},
        "rates": rates,
        "max_rate": max(rates.values()) if rates else 0.0,
        "breached_kinds": sorted(breached