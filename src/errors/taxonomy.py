"""Task execution, error taxonomy, and failure reporting."""

from __future__ import annotations

import enum
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


class ErrorCode(enum.Enum):
    """Stable, machine-readable error codes."""

    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    TOOL_SCHEMA_MISMATCH = "TOOL_SCHEMA_MISMATCH"
    RATE_LIMITED = "RATE_LIMITED"
    EMPTY_RESULT = "EMPTY_RESULT"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    PARSE_FAILURE = "PARSE_FAILURE"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    UNKNOWN = "UNKNOWN"


# Exceptions that should never be retried regardless of code.
_NON_RETRYABLE_EXCEPTIONS = (
    ValueError,
    TypeError,
    KeyError,
    AssertionError,
)

# Substrings matched against the exception type name / message.
_TIMEOUT_MARKERS = ("timeout", "timed out", "deadline")
_SCHEMA_MARKERS = ("schema", "validation", "unexpected field", "missing field")
_RATE_MARKERS = ("rate limit", "429", "too many requests", "throttl")
_AUTH_MARKERS = ("auth", "401", "403", "token expired", "unauthorized", "forbidden")
_PARSE_MARKERS = ("json", "parse", "decode", "invalid literal", "expecting value")
_BUDGET_MARKERS = ("budget", "quota", "spend", "cost limit")


@dataclass
class Classification:
    code: ErrorCode
    retryable: bool
    detail: str

    def as_tuple(self) -> Tuple[str, bool, str]:
        return self.code.value, self.retryable, self.detail


@dataclass
class TaskRecord:
    task_id: str
    name: str
    status: str = "pending"
    error_code: Optional[str] = None
    retryable: bool = False
    detail: str = ""
    attempts: int = 0
    started_at: Optional[float] = None
    finished_at: Optional[float] = None


@dataclass
class TaskStore:
    records: List[TaskRecord] = field(default_factory=list)

    def add(self, record: TaskRecord) -> TaskRecord:
        self.records.append(record)
        return record

    def failures(self) -> List[TaskRecord]:
        return [r for r in self.records if r.status == "failed"]


STORE = TaskStore()


def classify(exception: BaseException, context: Optional[Dict[str, Any]] = None) -> Tuple[str, bool, str]:
    """Map an exception to (code, retryable, detail).

    ``context`` may carry hints such as ``tool``, ``attempt``, ``budget_remaining``.
    """
    context = context or {}
    text = f"{type(exception).__name__}: {exception}".lower()
    detail = str(exception) or type(exception).__name__

    code = ErrorCode.UNKNOWN
    retryable = not isinstance(exception, _NON_RETRYABLE_EXCEPTIONS)

    if any(m in text for m in _TIMEOUT_MARKERS):
        code = ErrorCode.TOOL_TIMEOUT
        retryable = True
    elif any(m in text for m in _SCHEMA_MARKERS):
        code = ErrorCode.TOOL_SCHEMA_MISMATCH
        retryable = False
    elif any(m in text for m in _RATE_MARKERS):
        code = ErrorCode.RATE_LIMITED
        retryable = True
    elif any(m in text for m in _AUTH_MARKERS):
        code = ErrorCode.AUTH_EXPIRED
        retryable = True
    elif isinstance(exception, (json.JSONDecodeError, UnicodeDecodeError)) or any(
        m in text for m in _PARSE_MARKERS
    ):
        code = ErrorCode.PARSE_FAILURE
        retryable = False
    elif any(m in text for m in _BUDGET_MARKERS) or context.get("budget_exhausted"):
        code = ErrorCode.BUDGET_EXHAUSTED
        retryable = False
    elif isinstance(exception, StopIteration):
        code = ErrorCode.EMPTY_RESULT
        retryable = False

    if context.get("empty_result"):
        code = ErrorCode.EMPTY_RESULT
        retryable = False

    return Classification(code, retryable, detail).as_tuple()


def run_task(
    task_id: str,
    name: str,
    fn: Callable[[], Any],
    context: Optional[Dict[str, Any]] = None,
    store: TaskStore = STORE,
) -> TaskRecord:
    """Execute ``fn`` and record the outcome, classifying any exception."""
    record = store.add(TaskRecord(task_id=task_id, name=name))
    record.status = "running"
    record.started_at = time.time()
    record.attempts += 1
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001 - executor boundary
        code, retryable, detail = classify(exc, context)
        record.status = "failed"
        record.error_code = code
        record.retryable = retryable
        record.detail = detail
    else:
        record.status = "succeeded"
    record.finished_at = time.time()
    return record


def wrap_executor(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return a wrapper that classifies exceptions raised by ``fn``."""

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        context = kwargs.pop("context", None)
        try:
            return fn(*args, context=context, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            code, retryable, detail = classify(exc, context)
            raise ClassifiedError(code, retryable, detail) from exc

    return wrapper


class ClassifiedError(RuntimeError):
    def __init__(self, code: str, retryable: bool, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.retryable = retryable
        self.detail = detail


def render_recent_failures(store: TaskStore = STORE, limit: int = 25) -> str:
    """Group recent failures by error code with counts."""
    failures = store.failures()[-limit:]
    counts: Dict[str, int] = {}
    for record in failures:
        counts[record.error_code or ErrorCode.UNKNOWN.value] = (
            counts.get(record.error_code or ErrorCode.UNKNOWN.value, 0) + 1
        )

    lines = ["RECENT FAILURES"]
    if not counts:
        lines.append("  (none)")
    else:
        for code, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  {code}: {count}")
    return "\n".join(lines)