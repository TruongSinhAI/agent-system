```python
"""Task execution instrumentation: failure taxonomy, retry policy, and reporting.

Every task run is wrapped so that exceptions are classified into a stable
taxonomy, persisted to ``failures.jsonl``, and aggregated into a weekly
category histogram that is appended to the summary report.
"""

from __future__ import annotations

import json
import os
import time
import traceback
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional


# --------------------------------------------------------------------------
# Failure taxonomy
# --------------------------------------------------------------------------

class FailureCategory(str, Enum):
    TIMEOUT = "timeout"
    TOOL_ERROR = "tool_error"
    AUTH = "auth"
    SCHEMA_MISMATCH = "schema_mismatch"
    RATE_LIMIT = "rate_limit"
    UNKNOWN = "unknown"


TRANSIENT_CATEGORIES = frozenset(
    {FailureCategory.TIMEOUT, FailureCategory.RATE_LIMIT}
)

MAX_ATTEMPTS = 3  # 1 initial attempt + up to 3 retries
BASE_BACKOFF_SECONDS = 1.0
BACKOFF_JITTER = 0.25

FAILURES_PATH = Path(os.environ.get("FAILURES_JSONL", "failures.jsonl"))


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

_TIMEOUT_MARKERS = ("timeout", "timed out", "deadline exceeded", "etimedout")
_AUTH_MARKERS = (
    "unauthorized",
    "forbidden",
    "401",
    "403",
    "invalid token",
    "credential",
    "authentication",
)
_SCHEMA_MARKERS = (
    "schema mismatch",
    "unexpected field",
    "missing field",
    "validation error",
    "keyerror",
    "jsonschema",
)
_RATE_LIMIT_MARKERS = ("rate limit", "429", "too many requests", "throttl")
_TOOL_MARKERS = ("tool", "subprocess", "exit code", "command not found", "enoent")


def classify(exc: BaseException) -> FailureCategory:
    """Map an exception onto the failure taxonomy."""
    if isinstance(exc, TimeoutError):
        return FailureCategory.TIMEOUT

    text = f"{type(exc).__name__}: {exc}".lower()

    for marker in _TIMEOUT_MARKERS:
        if marker in text:
            return FailureCategory.TIMEOUT
    for marker in _AUTH_MARKERS:
        if marker in text:
            return FailureCategory.AUTH
    for marker in _SCHEMA_MARKERS:
        if marker in text:
            return FailureCategory.SCHEMA_MISMATCH
    for marker in _RATE_LIMIT_MARKERS:
        if marker in text:
            return FailureCategory.RATE_LIMIT
    for marker in _TOOL_MARKERS:
        if marker in text:
            return FailureCategory.TOOL_ERROR

    return FailureCategory.UNKNOWN


# --------------------------------------------------------------------------
# Failure records
# --------------------------------------------------------------------------

@dataclass
class FailureRecord:
    task_id: str
    ts: str
    category: str
    message: str
    stack_ref: str
    attempt_count: int
    was_retried: bool
    exc_type: str = ""
    retried_at: List[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)


def _stack_ref(exc: BaseException) -> str:
    """Stable, cheap reference into the traceback (file:lineno:function)."""
    tb = exc.__traceback__
    if tb is None:
        return "n/a"
    frames = traceback.extract_tb(tb)
    if not frames:
        return "n/a"
    f = frames[-1]
    return f"{f.filename}:{f.lineno}:{f.name}"


def _append_failure(record: FailureRecord, path: Path = FAILURES_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(record.to_json())
        fh.write("\n")


# --------------------------------------------------------------------------
# Backoff
# --------------------------------------------------------------------------

def backoff_seconds(attempt: int) -> float:
    """Exponential backoff: base * 2**(attempt-1), plus jitter."""
    delay = BASE_BACKOFF_SECONDS * (2 ** max(0, attempt - 1))
    return delay + (BACKOFF_JITTER * delay * (0.5 if attempt % 2 else 1.0))


def is_transient(category: FailureCategory) -> bool:
    return category in TRANSIENT_CATEGORIES


# --------------------------------------------------------------------------
# Wrapped execution
# --------------------------------------------------------------------------

def run_task(
    task_id: str,
    fn: Callable[[], Any],
    *,
    max_attempts: int = MAX_ATTEMPTS,
    failures_path: Path = FAILURES_PATH,
    on_retry: Optional[Callable[[FailureRecord], None]] = None,
) -> Any:
    """Execute ``fn`` with retry + failure instrumentation.

    Transient categories (timeout, rate_limit) are retried up to
    ``max_attempts`` with exponential backoff. All other categories fail
    fast. Every terminal failure is recorded in ``failures.jsonl``.
    """
    last_exc: Optional[BaseException] = None
    category = FailureCategory.UNKNOWN
    retried: List[str] = []

    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except BaseException as exc:  # noqa: BLE001 - classified below
            last_exc = exc
            category = classify(exc)

            if not is_transient(category) or attempt >= max_attempts:
                record = FailureRecord(
                    task_id=task_id,
                    ts=datetime.now(timezone.utc).isoformat(),
                    category=category.value,
                    message=str(exc),
                    stack_ref=_stack_ref(exc),
                    attempt_count=attempt,
                    was_retried=bool(retried),
                    exc_type=type(exc).__name__,
                    retried_at=retried,
                )
                _append_failure(record, failures_path)
                raise

            delay = backoff_seconds(attempt)
            retried.append(f"{attempt}:{category.value}")
            if on_retry is not None:
                on_retry(
                    FailureRecord(
                        task_id=task_id,
                        ts=datetime.now(timezone.utc).isoformat(),
                        category=category.value,
                        message=str(exc),
                        stack_ref=_stack_ref(exc),
                        attempt_count=attempt,
                        was_retried=True,
                        exc_type=type(exc).__name__,
                        retried_at=retried,
                    )
                )
            time.sleep(delay)

    # Unreachable: loop either returns or raises.
    assert last_exc is not None
    raise last_exc


# --------------------------------------------------------------------------
# Weekly histogram
# --------------------------------------------------------------------------

def weekly_histogram(
    failures_path: Path = FAILURES_PATH,
    weeks: int = 1,
) -> Dict[str, int]:
    """Count failures per category over the trailing ``weeks`` weeks."""
    cutoff = datetime.now(timezone.utc).timestamp() - (weeks * 7 * 86400)
    counts: Dict[str, int] = {c.value: 0 for c in FailureCategory}

    if not failures_path.exists():
        return counts

    with failures_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                counts[FailureCategory.UNKNOWN.value] += 1
                continue
            ts = rec.get("ts", "")
            try:
                when = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            except (ValueError, AttributeError):
                when = 0.0
            if when < cutoff:
                continue
            cat = rec.get("category", FailureCategory.UNKNOWN.value)
            counts[cat] = counts.get(cat, 0) + 1

    return counts


def render_histogram(counts: Dict[str, int], width: int = 30) -> str:
    total = sum(counts.values()) or 1
    lines = [f"Weekly failure histogram (total={total}):"]
    for cat in [c.value for c in FailureCategory]:
        n = counts.get(cat, 0)
        bar = "#" * int(round(width * n / total))
        lines.append(f"  {cat:<16} {n:>5} |{bar}")
    return "\n".