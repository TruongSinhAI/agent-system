"""Non-binary quality tracking for agent task outcomes.

This module replaces the single-bit "success" flag with a richer
``TaskOutcome`` record and exposes:

* ``TaskOutcome``          -- the schema (status/retries/latency/tokens/tools/overrides/rework)
* ``record()``             -- append one outcome to ``metrics/outcomes.jsonl``
* ``ReworkTracker``        -- flags ``user_rework`` when the same ``task_signature``
                              is re-submitted within 10 minutes
* ``python -m src.metrics.quality_signals --report --window 7d``

Composite quality score::

    quality_score = 1 - (0.4*retry_rate + 0.3*rework_rate + 0.3*override_rate)
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTCOMES_PATH = REPO_ROOT / "metrics" / "outcomes.jsonl"

REWORK_WINDOW_SECONDS = 10 * 60  # same task_signature within 10 minutes == rework

STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
VALID_STATUSES = (STATUS_SUCCESS, STATUS_PARTIAL, STATUS_FAILED)

# Composite score weights.
W_RETRY = 0.4
W_REWORK = 0.3
W_OVERRIDE = 0.3

_WINDOW_UNITS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------
@dataclass
class TaskOutcome:
    """One completed (or aborted) task, scored on more than one axis."""

    task_signature: str
    status: str  # success | partial | failed
    retries: int = 0
    latency_ms: int = 0
    tokens_used: int = 0
    tool_calls: int = 0
    tool_call_errors: int = 0
    human_override: bool = False
    user_rework: bool = False
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    task_id: Optional[str] = None
    agent: Optional[str] = None
    error: Optional[str] = None

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(
                f"status must be one of {VALID_STATUSES}, got {self.status!r}"
            )
        for name in ("retries", "latency_ms", "tokens_used", "tool_calls", "tool_call_errors"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative int, got {value!r}")

    # -- serialisation ----------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "TaskOutcome":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in raw.items() if k in known})


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------
def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def append_outcome(outcome: TaskOutcome, path: Path = DEFAULT_OUTCOMES_PATH) -> Path:
    """Append one outcome as a single JSON line."""
    _ensure_parent(path)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(outcome.to_dict(), sort_keys=True) + "\n")
    return path


def record(
    *,
    task_signature: str,
    status: str,
    retries: int = 0,
    latency_ms: int = 0,
    tokens_used: int = 0,
    tool_calls: int = 0,
    tool_call_errors: int = 0,
    human_override: bool = False,
    user_rework: bool = False,
    task_id: Optional[str] = None,
    agent: Optional[str] = None,
    error: Optional[str] = None,
    path: Path = DEFAULT_OUTCOMES_PATH,
) -> TaskOutcome:
    """Convenience wrapper: build an outcome and persist it."""
    outcome = TaskOutcome(
        task_signature=task_signature,
        status=status,
        retries=retries,
        latency_ms=latency_ms,
        tokens_used=tokens_used,
        tool_calls=tool_calls,
        tool_call_errors=tool_call_errors,
        human_override=human_override,
        user_rework=user_rework,
        task_id=task_id,
        agent=agent,
        error=error,
    )
    append_outcome(outcome, path)
    return outcome


def load_outcomes(
    path: Path = DEFAULT_OUTCOMES_PATH,
    since: Optional[datetime] = None,
) -> List[TaskOutcome]:
    """Read the JSONL log, optionally filtered to records at/after ``since``."""
    if not path.exists():
        return []
    outcomes: List[TaskOutcome] = []
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                print(f"[quality_signals] skipping malformed line {lineno}", file=sys.stderr)
                continue
            try:
                outcome = TaskOutcome.from_dict(raw)
            except (TypeError, ValueError):
                print(f"[quality_signals] skipping invalid record on line {lineno}", file=sys.stderr)
                continue
            if since is not None:
                ts = _parse_ts(outcome.timestamp)
                if ts is not None and ts < since:
                    continue
            outcomes.append(outcome)
    return outcomes


def _parse_ts(value: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------
# Rework detection
# --------------------------------------------------------------------------
class ReworkTracker:
    """Marks an outcome as ``user_rework`` when a task_signature repeats fast.

    A signature is "recent" if it was submitted within the last
    ``REWORK_WINDOW_SECONDS`` (10 minutes). The first submission of a
    signature is never rework.
    """

    def __init__(self, window_seconds: int = REWORK_WINDOW_SECONDS) -> None:
        self.window_seconds = window_seconds
        self._last_seen: Dict[str, float] = {}

    def is_rework(self, task_signature: str, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        last = self._last_seen.get(task_signature)
        self._last_seen[task_signature]