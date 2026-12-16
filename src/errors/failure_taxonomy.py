"""kb.failures — structured failure capture layer for the task executor.

Wraps any task executor in a decorator that catches exceptions, classifies
them against a closed failure taxonomy, and appends a structured record to
``logs/failures.jsonl``.

Record schema (one JSON object per line)::

    {
      "timestamp":    "2024-05-17T09:12:44.512Z",
      "task_type":    "summarize_document",
      "failure_code": "TOOL_ERROR",
      "message":      "browser.fetch: connection reset",
      "trace_id":     "9f2c1e7a4b8d4f31",
      "retry_of":     "3c81ab0d9e4f42b7"
    }

``retry_of`` holds the ``trace_id`` of the attempt this one is retrying, or
``None`` for a first attempt.

CLI::

    kb failures --group failure_code        # RECENT FAILURES by code
    kb failures --group task_type
    kb failures --limit 20 --json
"""

from __future__ import annotations

import argparse
import enum
import functools
import json
import os
import traceback
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Type

FAILURES_PATH = Path(os.environ.get("KB_FAILURES_PATH", "logs/failures.jsonl"))

RECORD_FIELDS = (
    "timestamp",
    "task_type",
    "failure_code",
    "message",
    "trace_id",
    "retry_of",
)


# --------------------------------------------------------------------------
# Taxonomy
# --------------------------------------------------------------------------
@enum.unique
class FailureCode(enum.Enum):
    """Closed taxonomy of failure codes."""

    TOOL_ERROR = "TOOL_ERROR"
    TIMEOUT = "TIMEOUT"
    VALIDATION = "VALIDATION"
    RATE_LIMIT = "RATE_LIMIT"
    CONTEXT_OVERFLOW = "CONTEXT_OVERFLOW"
    PERMISSION = "PERMISSION"
    PROMPT_AMBIGUITY = "PROMPT_AMBIGUITY"
    KB_MISS = "KB_MISS"
    UNKNOWN = "UNKNOWN"

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.value

    @classmethod
    def coerce(cls, value: Any) -> "FailureCode":
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.upper())
            except ValueError:
                return cls.UNKNOWN
        return cls.UNKNOWN


# Default remediation hint per code; callers may override.
DEFAULT_RECOVERY: Dict[FailureCode, str] = {
    FailureCode.TOOL_ERROR: "fallback_tool",
    FailureCode.TIMEOUT: "retry_backoff",
    FailureCode.VALIDATION: "repair_and_retry",
    FailureCode.RATE_LIMIT: "retry_backoff",
    FailureCode.CONTEXT_OVERFLOW: "summarize_context",
    FailureCode.PERMISSION: "escalate_human",
    FailureCode.PROMPT_AMBIGUITY: "clarify_prompt",
    FailureCode.KB_MISS: "reindex_and_retry",
    FailureCode.UNKNOWN: "escalate_human",
}

# Substring / type hints used by the default classifier.
_TIMEOUT_HINTS = ("timeout", "timed out", "deadlineexceeded")
_RATE_LIMIT_HINTS = ("rate limit", "ratelimit", "429", "too many requests")
_TOOL_HINTS = ("toolexecutionfailed", "tool_error", "subprocess", "connection")
_VALIDATION_HINTS = ("validation", "schemavalidationerror", "invalid field")
_CONTEXT_HINTS = ("contextoverflow", "context length", "toomanytokens", "window")
_PERMISSION_HINTS = ("permission", "forbidden", "unauthorized", "denied", "403")
_AMBIGUITY_HINTS = ("ambiguous", "ambiguity", "unclear", "multiple matches")
_KB_MISS_HINTS = ("kbmiss", "no match", "not found in kb", "empty result", "miss")


def classify(exception: BaseException, trace: str = "") -> FailureCode:
    """Map an exception (and its traceback text) onto the failure taxonomy.

    An exception may declare its own code via a ``failure_code`` attribute;
    otherwise a heuristic over the type name, message and trace is used.
    """
    declared = getattr(exception, "failure_code", None)
    if declared is not None:
        return FailureCode.coerce(declared)

    blob = f"{type(exception).__name__} {exception} {trace}".lower()

    if any(h in blob for h in _TIMEOUT_HINTS):
        return FailureCode.TIMEOUT
    if any(h in blob for h in _RATE_LIMIT_HINTS):
        return FailureCode.RATE_LIMIT
    if any(h in blob for h in _CONTEXT_HINTS):
        return FailureCode.CONTEXT_OVERFLOW
    if any(h in blob for h in _PERMISSION_HINTS):
        return FailureCode.PERMISSION
    if any(h in blob for h in _KB_MISS_HINTS):
        return FailureCode.KB_MISS
    if any(h in blob for h in _AMBIGUITY_HINTS):
        return FailureCode.PROMPT_AMBIGUITY
    if any(h in blob for h in _VALIDATION_HINTS):
        return FailureCode.VALIDATION
    if any(h in blob for h in _TOOL_HINTS):
        return FailureCode.TOOL_ERROR
    return FailureCode.UNKNOWN


def new_trace_id() -> str:
    return uuid.uuid4().hex[:16]


# --------------------------------------------------------------------------
# Sink
# --------------------------------------------------------------------------
@dataclass
class FailureRecord:
    timestamp: str
    task_type: str
    failure_code: str
    message: str
    trace_id: str
    retry_of: Optional[str] = None

    def to_json(self) -> str:
        return json.dumps(
            {k: getattr(self, k) for k in RECORD_FIELDS},
            ensure_ascii=False,
            sort_keys=False,
        )


class FailureSink:
    """Append-only JSONL writer with best-effort durability."""

    def __init__(self, path: Path | str = FAILURES_PATH) -> None:
        self.path = Path(path)

    def write(self, record: FailureRecord) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(record.to_json() + "\n")
            fh.flush()
            os.fsync(fh.fileno())


# --------------------------------------------------------------------------
# Decorator
# --------------------------------------------------------------------------
def capture_failures(
    func: Optional[Callable[..., Any]] = None,
    *,
    task_type: Optional[str] = None,
    sink: Optional[FailureSink] = None,
    reraise: bool = True,
    on_failure: Optional[Callable[[BaseException, FailureRecord], Any]] = None,
) -> Callable:
    """Wrap a task executor so failures are persisted to ``logs/failures.jsonl``.

    ``task_type`` defaults to the qualified function name. ``retry_of`` is read
    from the ``retry_of`` kwarg (the trace_id of the attempt being retried),
    else ``None``.
    """

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        name = task_type or fn.__qualname__
        target_sink = sink or FailureSink()

        @functools.wraps(fn)