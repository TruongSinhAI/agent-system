```python
"""kb.failures — structured failure capture layer for the task executor.

Wraps any task executor in a decorator that catches exceptions, classifies
them against a fixed taxonomy, and appends a structured record to
``logs/failures.jsonl``.

Record schema (one JSON object per line)::

    {
      "ts":              "2024-05-17T09:12:44.512Z",
      "task_type":       "summarize_document",
      "prompt_hash":     "sha256:1f4c...",
      "error_class":     "TOOL_ERROR",
      "error_message":   "browser.fetch: connection reset",
      "stack":           "Traceback ...",
      "retry_count":     2,
      "recovery_action": "retry_backoff"
    }

CLI::

    kb failures --group error_class          # top failure classes
    kb failures --group task_type
    kb failures --limit 20 --json
"""

from __future__ import annotations

import argparse
import enum
import functools
import hashlib
import json
import os
import time
import traceback
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Type

FAILURES_PATH = Path(os.environ.get("KB_FAILURES_PATH", "logs/failures.jsonl"))

RECORD_FIELDS = (
    "ts",
    "task_type",
    "prompt_hash",
    "error_class",
    "error_message",
    "stack",
    "retry_count",
    "recovery_action",
)


# --------------------------------------------------------------------------
# Taxonomy
# --------------------------------------------------------------------------
@enum.unique
class FailureClass(enum.Enum):
    """Closed taxonomy of failure classes."""

    TIMEOUT = "TIMEOUT"
    TOOL_ERROR = "TOOL_ERROR"
    VALIDATION = "VALIDATION"
    RATE_LIMIT = "RATE_LIMIT"
    PROMPT_MALFORMED = "PROMPT_MALFORMED"
    UNKNOWN = "UNKNOWN"

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.value

    @classmethod
    def coerce(cls, value: Any) -> "FailureClass":
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.upper())
            except ValueError:
                return cls.UNKNOWN
        return cls.UNKNOWN


# Default recovery action per class; callers may override.
DEFAULT_RECOVERY: Dict[FailureClass, str] = {
    FailureClass.TIMEOUT: "retry_backoff",
    FailureClass.TOOL_ERROR: "fallback_tool",
    FailureClass.VALIDATION: "repair_and_retry",
    FailureClass.RATE_LIMIT: "retry_backoff",
    FailureClass.PROMPT_MALFORMED: "rebuild_prompt",
    FailureClass.UNKNOWN: "escalate_human",
}

# Substring / type hints used by the default classifier.
_TIMEOUT_HINTS = ("timeout", "timed out", "deadlineexceeded")
_RATE_LIMIT_HINTS = ("rate limit", "ratelimit", "429", "too many requests")
_TOOL_HINTS = ("toolexecutionfailed", "tool_error", "subprocess", "connection")
_VALIDATION_HINTS = ("validation", "schemavalidationerror", "invalid field")
_PROMPT_HINTS = ("promptmalformed", "unterminated", "token limit", "template")


def classify(exc: BaseException, hints: Optional[Iterable[str]] = None) -> FailureClass:
    """Map an exception onto the taxonomy.

    An exception may declare its own class via a ``failure_class`` attribute;
    otherwise a heuristic over the type name and message is used.
    """
    declared = getattr(exc, "failure_class", None)
    if declared is not None:
        return FailureClass.coerce(declared)

    blob = f"{type(exc).__name__} {exc}".lower()
    if hints:
        blob = blob + " " + " ".join(h.lower() for h in hints)

    if any(h in blob for h in _TIMEOUT_HINTS):
        return FailureClass.TIMEOUT
    if any(h in blob for h in _RATE_LIMIT_HINTS):
        return FailureClass.RATE_LIMIT
    if any(h in blob for h in _TOOL_HINTS):
        return FailureClass.TOOL_ERROR
    if any(h in blob for h in _VALIDATION_HINTS):
        return FailureClass.VALIDATION
    if any(h in blob for h in _PROMPT_HINTS):
        return FailureClass.PROMPT_MALFORMED
    return FailureClass.UNKNOWN


# --------------------------------------------------------------------------
# Prompt hashing
# --------------------------------------------------------------------------
def prompt_hash(prompt: Any) -> str:
    """Stable, non-reversible hash of a prompt payload."""
    if isinstance(prompt, (bytes, bytearray)):
        raw = bytes(prompt)
    elif isinstance(prompt, str):
        raw = prompt.encode("utf-8")
    else:
        raw = json.dumps(prompt, sort_keys=True, default=str).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()[:16]


# --------------------------------------------------------------------------
# Sink
# --------------------------------------------------------------------------
@dataclass
class FailureRecord:
    ts: str
    task_type: str
    prompt_hash: str
    error_class: str
    error_message: str
    stack: str
    retry_count: int
    recovery_action: str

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
    """Wrap a task executor so failures are recorded to ``logs/failures.jsonl``.

    ``task_type`` defaults to the qualified function name. The prompt is taken
    from the first positional argument (or ``prompt=`` kwarg) and hashed.
    ``retry_count`` is read from the ``retry_count`` kwarg if present, else 0.
    """

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        name = task_type or fn.__qualname__
        target_sink = sink or FailureSink()

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            prompt = kwargs.get("prompt", args[0] if args else None)
            retry_count = int(kwargs.get("retry_count", 0) or 0)
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - capture layer is total
                cls = classify(exc)
                record = FailureRecord(
                    ts=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    task_type=name,
                    prompt_hash=prompt_hash(prompt),
                    error_class=cls.value,
                    error_message=f"{type(exc).__name__}: {exc}",
                    stack=traceback.format_exc(),
                    retry_count=retry_count,
                    recovery_action=DEFAULT_RECOVERY[cls],
                )
                try:
                    target_sink.write(record)
                except OSError:
                    pass  # never let logging mask the original failure
                if on_failure is not None:
                    on_failure(exc, record)
                if reraise:
                    raise
                return None

        wrapper.failure_task_type = name  # type: ignore[attr-defined]
        return wrapper

    return decorate if func is None else decorate(func)


# --------------------------------------------------------------------------
# Reading / aggregation
# --------------------------------------------------------------------------
def iter_records(path: Path | str = FAILURES_PATH) -> Iterator[Dict[str, Any]]:
    p = Path(path)
    if not p.exists():