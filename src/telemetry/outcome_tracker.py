```python
"""Graded outcome telemetry for the task executor.

Records outcomes on a graded scale rather than a binary success/failure flag.
A task that required a retry, a fallback path, a prompt rewrite, or a manual
override is logged as ``near_miss`` even when it ultimately reports success.

Persistence target: ``data/telemetry/outcomes.parquet`` with a rolling
90-day retention window.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

import pandas as pd

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_OUTCOME_PATH = Path("data/telemetry/outcomes.parquet")
ROLLING_WINDOW_DAYS = 90
FLUSH_EVERY_N_ROWS = 32


class OutcomeStatus(str, Enum):
    SUCCESS = "success"
    NEAR_MISS = "near_miss"
    RETRY = "retry"
    FAILED = "failed"


# Events that degrade a task from a clean success to a near miss.
NEAR_MISS_CAUSES = frozenset(
    {"retry", "fallback", "prompt_rewrite", "manual_override"}
)


# ---------------------------------------------------------------------------
# Outcome record
# ---------------------------------------------------------------------------


@dataclass
class Outcome:
    """A single graded task outcome."""

    task_id: str
    timestamp: datetime
    status: OutcomeStatus
    attempt_count: int = 1
    latency_ms: float = 0.0
    token_cost: int = 0
    confidence_score: float = 1.0
    recovered: bool = False
    causes: List[str] = field(default_factory=list)
    fallback_used: bool = False
    prompt_rewritten: bool = False
    manual_override: bool = False
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.timestamp, str):
            self.timestamp = datetime.fromisoformat(self.timestamp)
        if self.timestamp.tzinfo is None:
            self.timestamp = self.timestamp.replace(tzinfo=timezone.utc)
        self.status = OutcomeStatus(self.status)
        self.confidence_score = max(0.0, min(1.0, float(self.confidence_score)))
        self.attempt_count = max(1, int(self.attempt_count))

    # -- derived helpers ---------------------------------------------------

    @property
    def near_miss(self) -> bool:
        return self.status is OutcomeStatus.NEAR_MISS

    def to_row(self) -> Dict[str, Any]:
        row = asdict(self)
        row["timestamp"] = self.timestamp.isoformat()
        row["status"] = self.status.value
        row["causes"] = "|".join(self.causes)
        return row

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "Outcome":
        row = dict(row)
        causes = row.get("causes") or ""
        row["causes"] = [c for c in str(causes).split("|") if c]
        row["timestamp"] = datetime.fromisoformat(str(row["timestamp"]))
        return cls(**row)


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class OutcomeStore:
    """Append-only parquet store with rolling-window retention."""

    def __init__(
        self,
        path: Path | str = DEFAULT_OUTCOME_PATH,
        window_days: int = ROLLING_WINDOW_DAYS,
        flush_every: int = FLUSH_EVERY_N_ROWS,
    ) -> None:
        self.path = Path(path)
        self.window_days = window_days
        self.flush_every = flush_every
        self._buffer: List[Outcome] = []
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # -- writing -----------------------------------------------------------

    def record(self, outcome: Outcome) -> Outcome:
        self._buffer.append(outcome)
        if len(self._buffer) >= self.flush_every:
            self.flush()
        return outcome

    def flush(self) -> None:
        if not self._buffer:
            return
        frame = pd.DataFrame([o.to_row() for o in self._buffer])
        self._buffer.clear()
        if self.path.exists():
            existing = pd.read_parquet(self.path)
            frame = pd.concat([existing, frame], ignore_index=True)
        frame.to_parquet(self.path, index=False)

    def prune(self) -> int:
        """Drop rows older than the rolling window. Returns rows removed."""
        if not self.path.exists():
            return 0
        frame = self._read()
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.window_days)
        stamps = pd.to_datetime(frame["timestamp"], utc=True, format="mixed")
        keep = stamps >= cutoff
        removed = int((~keep).sum())
        if removed:
            frame.loc[keep].to_parquet(self.path, index=False)
        return removed

    # -- reading -----------------------------------------------------------

    def _read(self) -> pd.DataFrame:
        if not self.path.exists():
            return pd.DataFrame(
                columns=[
                    "task_id",
                    "timestamp",
                    "status",
                    "attempt_count",
                    "latency_ms",
                    "token_cost",
                    "confidence_score",
                    "recovered",
                    "causes",
                ]
            )
        return pd.read_parquet(self.path)

    def read(self, days: Optional[int] = None) -> pd.DataFrame:
        frame = self._read()
        if frame.empty:
            return frame
        window = self.window_days if days is None else days
        cutoff = datetime.now(timezone.utc) - timedelta(days=window)
        stamps = pd.to_datetime(frame["timestamp"], utc=True, format="mixed")
        return frame.loc[stamps >= cutoff].copy()

    # -- metrics -----------------------------------------------------------

    def get_near_miss_rate(self, days: int = 7) -> float:
        """Fraction of graded outcomes that are near misses over `days`."""
        frame = self.read(days=days)
        if frame.empty:
            return 0.0
        near = (frame["status"] == OutcomeStatus.NEAR_MISS.value).sum()
        return float(near) / float(len(frame))

    def get_retry_distribution(self, days: int = ROLLING_WINDOW_DAYS) -> pd.Series:
        """Histogram of attempt counts, indexed by attempt_count."""
        frame = self.read(days=days)
        if frame.empty:
            return pd.Series(dtype="int64", name="tasks")
        counts = frame["attempt_count"].value_counts().sort_index()
        counts.name = "tasks"
        return counts


# ---------------------------------------------------------------------------
# Instrumented executor
# ---------------------------------------------------------------------------


class TaskExecutor:
    """Wraps a task callable and grades every completion."""

    def __init__(
        self,
        store: Optional[OutcomeStore] = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self.store = store or OutcomeStore()
        self._clock = clock

    def execute(
        self,
        task_id: str,
        fn: Callable[..., Any],
        *args: Any,
        max_attempts: int = 3,
        token_cost: int = 0,
        confidence_score: float = 1.0,
        **kwargs: Any,
    ) -> Any:
        """Run `fn`, grading the result.

        Any retry, fallback path, prompt rewrite, or manual override marks the
        outcome as ``near_miss`` even when the task ultimately succeeds.
        """
        started = self._clock()
        attempt = 0
        last_error: Optional[Exception] = None
        result: Any = None
        succeeded = False

        while attempt < max_attempts:
            attempt += 1
            try:
                result = fn(*args, **kwargs)
                succeeded = True
                break
            except Exception as exc:  # noqa: BLE001 - graded by status
                last_error = exc
                if attempt < max_attempts:
                    continue

        latency_ms = (self._clock() - started) * 1000.0
        causes: List[str] = []

        if attempt > 1:
            causes.append("retry")
        if kwargs.get("fallback_used"):
            causes.append("fallback")
        if kwargs.get("prompt_rewritten"):
            causes.append("prompt_rewrite")
        if kwargs.get("manual_override"):
            causes.append("manual_override")

        degraded = any(c in NEAR_MISS_CAUSES for c in causes)

        if succeeded:
            status = OutcomeStatus.NEAR_MISS if degraded else OutcomeStatus.SUCCESS
        else:
            status = OutcomeStatus.FAILED
            if attempt > 1:
                causes.append("retry")