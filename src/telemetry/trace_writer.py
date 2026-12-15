"""Trace record enrichment, schema versioning, and validation.

Adds structured fields that were previously absent from trace records:

* ``task_type``      – classification of the traced task
* ``retry_count``    – number of retries performed for the task
* ``tool_calls``     – ordered list of tool invocations (name + args hash)
* ``duration_ms``    – per-step duration, recorded inside each step
* ``cache_hit``      – whether the step was served from cache
* ``kb_entry_id``    – knowledge-base entry referenced by the step

Also introduces ``schema_version`` on every record, a validation step that
rejects records missing required keys, and a daily counter of rejected
records emitted at WARN level.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2

REQUIRED_RECORD_KEYS = (
    "trace_id",
    "schema_version",
    "task_type",
    "retry_count",
    "tool_calls",
    "steps",
)

REQUIRED_STEP_KEYS = (
    "step_id",
    "name",
    "duration_ms",
    "cache_hit",
)

TOOL_CALL_KEYS = ("name", "args_hash")

_ALLOWED_TASK_TYPES = frozenset(
    {"retrieval", "generation", "tool_use", "validation", "other"}
)


class TraceValidationError(ValueError):
    """Raised when a trace record fails schema validation."""

    def __init__(self, trace_id: Optional[str], missing: Sequence[str]) -> None:
        self.trace_id = trace_id
        self.missing = list(missing)
        super().__init__(
            "trace record %s missing required keys: %s"
            % (trace_id or "<unknown>", ", ".join(self.missing) or "<none>")
        )


@dataclass
class RejectedCounter:
    """Daily count of rejected trace records."""

    _counts: Dict[date, int] = field(default_factory=lambda: defaultdict(int))
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def increment(self, day: Optional[date] = None) -> int:
        key = day or date.today()
        with self._lock:
            self._counts[key] += 1
            return self._counts[key]

    def count(self, day: Optional[date] = None) -> int:
        key = day or date.today()
        with self._lock:
            return self._counts.get(key, 0)

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return {d.isoformat(): c for d, c in sorted(self._counts.items())}


_rejected = RejectedCounter()


def rejected_records_today() -> int:
    """Number of records rejected by validation so far today."""
    return _rejected.count()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _hash_args(args: Any) -> str:
    import hashlib

    try:
        payload = repr(sorted(args.items())) if isinstance(args, Mapping) else repr(args)
    except Exception:  # pragma: no cover - defensive
        payload = repr(args)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def enrich_record(
    record: Mapping[str, Any],
    *,
    task_type: str = "other",
    retry_count: int = 0,
    tool_calls: Optional[Iterable[Mapping[str, Any]]] = None,
    kb_entry_id: Optional[str] = None,
    cache_hit: Optional[bool] = None,
) -> Dict[str, Any]:
    """Return a copy of ``record`` enriched with the structured fields."""

    out: Dict[str, Any] = dict(record)
    out.setdefault("trace_id", uuid.uuid4().hex)
    out["schema_version"] = SCHEMA_VERSION
    out["task_type"] = task_type if task_type in _ALLOWED_TASK_TYPES else "other"
    out["retry_count"] = int(retry_count)

    calls: List[Dict[str, Any]] = []
    for call in tool_calls or ():
        name = call.get("name")
        if not name:
            continue
        calls.append(
            {
                "name": str(name),
                "args_hash": call.get("args_hash") or _hash_args(call.get("args")),
            }
        )
    out["tool_calls"] = calls

    steps: List[Dict[str, Any]] = []
    for step in out.get("steps") or ():
        s = dict(step)
        s.setdefault("step_id", uuid.uuid4().hex[:12])
        s.setdefault("name", "step")
        s.setdefault("duration_ms", 0)
        s["cache_hit"] = bool(s.get("cache_hit", cache_hit or False))
        steps.append(s)
    out["steps"] = steps

    if kb_entry_id is not None:
        out["kb_entry_id"] = kb_entry_id
    elif steps and "kb_entry_id" in steps[0]:
        out["kb_entry_id"] = steps[0]["kb_entry_id"]

    out["enriched_at_ms"] = _now_ms()
    return out


def validate_record(record: Mapping[str, Any]) -> List[str]:
    """Return the list of missing required keys for ``record``."""

    missing = [k for k in REQUIRED_RECORD_KEYS if k not in record]
    if "schema_version" not in record or record.get("schema_version") != SCHEMA_VERSION:
        if "schema_version" not in missing:
            missing.append("schema_version")
    for step in record.get("steps") or ():
        missing.extend(
            "steps.%s" % k for k in REQUIRED_STEP_KEYS if k not in step
        )
    for call in record.get("tool_calls") or ():
        missing.extend(
            "tool_calls.%s" % k for k in TOOL_CALL_KEYS if k not in call
        )
    return missing


def validate_or_reject(
    record: Mapping[str, Any],
    *,
    on_reject: Optional[Callable[[Dict[str, Any], List[str]], None]] = None,
) -> Dict[str, Any]:
    """Validate ``record``; reject (log WARN + count) if keys are missing."""

    missing = validate_record(record)
    if not missing:
        return dict(record)

    trace_id = record.get("trace_id")
    total = _rejected.increment()
    logger.warning(
        "rejecting trace record %s: missing required keys %s (rejected today: %d)",
        trace_id or "<unknown>",
        ", ".join(missing),
        total,
    )
    if on_reject is not None:
        on_reject(dict(record), missing)
    raise TraceValidationError(trace_id, missing)


def process(
    records: Iterable[Mapping[str, Any]],
    *,
    enrich: Optional[Callable[[Mapping[str, Any]], Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Enrich then validate a batch of records, dropping rejected ones."""

    accepted: List[Dict[str, Any]] = []
    for raw in records:
        enriched = enrich(raw) if enrich is not None else enrich_record(raw)
        try:
            accepted.append(validate_or_reject(enriched))
        except TraceValidationError:
            continue
    return accepted