```python
"""Structured failure logging for the agent runtime.

Replaces the previous untyped failure log with a structured failure record.

Every exception raised inside the runtime is routed through
``classify_failure()``, which pattern-matches on the exception type and its
message to assign a ``FailureClass`` (defaulting to ``UNKNOWN``).  The
resulting ``FailureRecord`` is appended to ``logs/failures.jsonl`` as one
JSON object per line.

The ``RECENT FAILURES`` report groups records by ``failure_class``, prints the
count per class plus the top 3 ``error_hash`` values for that class, and raises
an alert when ``UNKNOWN`` accounts for more than 20% of all failures.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import traceback
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

LOG_DIR = Path(os.environ.get("FAILURE_LOG_DIR", "logs"))
FAILURE_LOG = LOG_DIR / "failures.jsonl"
UNKNOWN_RATE_ALERT_THRESHOLD = 0.20
TOP_N_HASHES_PER_CLASS = 3


class FailureClass(str, Enum):
    """Coarse classification of a runtime failure."""

    TIMEOUT = "TIMEOUT"
    TOOL_ERROR = "TOOL_ERROR"
    VALIDATION = "VALIDATION"
    RATE_LIMIT = "RATE_LIMIT"
    AUTH = "AUTH"
    PROMPT_AMBIGUITY = "PROMPT_AMBIGUITY"
    DEPENDENCY_MISSING = "DEPENDENCY_MISSING"
    UNKNOWN = "UNKNOWN"


@dataclass
class FailureRecord:
    """A single structured failure event."""

    timestamp: str
    task_id: str
    task_type: str
    failure_class: FailureClass
    tool_name: str
    error_hash: str
    retry_count: int
    recovered: bool = False

    def to_json(self) -> str:
        payload = asdict(self)
        payload["failure_class"] = self.failure_class.value
        return json.dumps(payload, sort_keys=True)


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

_CLASS_PATTERNS: list[tuple[FailureClass, tuple[type[BaseException], ...], tuple[str, ...]]] = [
    (
        FailureClass.TIMEOUT,
        (TimeoutError,),
        ("timed out", "timeout", "deadline exceeded", "read timeout", "connect timeout"),
    ),
    (
        FailureClass.RATE_LIMIT,
        (),
        ("rate limit", "429", "too many requests", "quota exceeded", "throttl"),
    ),
    (
        FailureClass.AUTH,
        (PermissionError,),
        ("unauthorized", "forbidden", "401", "403", "invalid api key", "authentication", "permission denied"),
    ),
    (
        FailureClass.VALIDATION,
        (ValueError, TypeError),
        ("validation", "invalid schema", "missing required", "schema mismatch", "does not match"),
    ),
    (
        FailureClass.DEPENDENCY_MISSING,
        (ModuleNotFoundError, ImportError, FileNotFoundError),
        ("no module named", "not found", "missing dependency", "command not found", "dll load failed"),
    ),
    (
        FailureClass.PROMPT_AMBIGUITY,
        (),
        ("ambiguous", "unclear instruction", "could not determine intent", "multiple interpretations", "prompt ambiguity"),
    ),
    (
        FailureClass.TOOL_ERROR,
        (),
        ("tool", "exit code", "non-zero exit", "subprocess", "traceback", "returned error", "stderr"),
    ),
]


def classify_failure(exc: BaseException) -> FailureClass:
    """Map an exception to a ``FailureClass``.

    Pattern-matches on the exception type first, then on the (lower-cased)
    message.  Falls back to ``FailureClass.UNKNOWN`` when nothing matches.
    """

    text = f"{type(exc).__name__}: {exc}".lower()

    for failure_class, types, needles in _CLASS_PATTERNS:
        if types and isinstance(exc, types):
            return failure_class
    for failure_class, _types, needles in _CLASS_PATTERNS:
        if any(needle in text for needle in needles):
            return failure_class

    return FailureClass.UNKNOWN


def error_hash(exc: BaseException) -> str:
    """Stable 12-char hash of the exception's normalised signature."""

    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    location = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else "<unknown>"
    signature = f"{type(exc).__name__}|{location}|{re.sub(r'0x[0-9a-f]+', '0x*', str(exc))}"
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------


def log_failure(
    exc: BaseException,
    *,
    task_id: str,
    task_type: str,
    tool_name: str = "",
    retry_count: int = 0,
    recovered: bool = False,
) -> FailureRecord:
    """Classify ``exc`` and append the resulting record to the failure log."""

    record = FailureRecord(
        timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        task_id=task_id,
        task_type=task_type,
        failure_class=classify_failure(exc),
        tool_name=tool_name,
        error_hash=error_hash(exc),
        retry_count=retry_count,
        recovered=recovered,
    )

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with FAILURE_LOG.open("a", encoding="utf-8") as handle:
        handle.write(record.to_json() + "\n")

    return record


# --------------------------------------------------------------------------
# Reading / reporting
# --------------------------------------------------------------------------


def read_failures(path: Path = FAILURE_LOG) -> Iterator[FailureRecord]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            yield FailureRecord(
                timestamp=payload.get("timestamp", ""),
                task_id=payload.get("task_id", ""),
                task_type=payload.get("task_type", ""),
                failure_class=FailureClass(payload.get("failure_class", "UNKNOWN")),
                tool_name=payload.get("tool_name", ""),
                error_hash=payload.get("error_hash", ""),
                retry_count=int(payload.get("retry_count", 0)),
                recovered=bool(payload.get("recovered", False)),
            )


def recent_failures(limit: int = 200, path: Path = FAILURE_LOG) -> list[FailureRecord]:
    records = list(read_failures(path))
    return records[-limit:]


def render_report(records: Iterable[FailureRecord]) -> str:
    """Render the ``RECENT FAILURES`` report grouped by failure class."""

    records = list(records)
    by_class: dict[FailureClass, list[FailureRecord]] = defaultdict(list)
    for record in records:
        by_class[record.failure_class].append(record)

    total = len(records)
    lines = ["RECENT FAILURES", f"total: {total}"]

    for failure_class in sorted(by_class, key=lambda c: (-len(by_class[c]), c.value)):
        group = by_class[failure_class]
        lines.append(f"\n[{failure_class.value}] count={len(group)}")
        hashes = Counter(r.error_hash for r in group).most_common(TOP_N_HASHES_PER_CLASS)
        for error_hash_value, count in hashes:
            lines.append(f"  {error_hash_value} x{count}")

    unknown_count = len(by_class.get(FailureClass.UNKNOWN, []))
    unknown_rate = (unknown_count / total) if total else 0.0
    if total and unknown_rate > UNKNOWN_RATE_ALERT_THRESHOLD:
        lines.append(
            f"\nALERT: UNKNOWN rate {unknown_rate:.1%} "
            f"({unknown_count}/{total}) exceeds {UNKNOWN_RATE_ALERT_THRESHOLD:.0