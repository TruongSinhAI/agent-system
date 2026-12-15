```python
"""Anomaly detection over daily task and knowledge-base metrics.

This module watches four failure modes that are easy to miss because they
look like *quiet* days rather than loud ones:

1. ``VOLUME_DROP``      -- daily task volume falls more than 50% below the
                           trailing 7-day mean (upstream stopped producing).
2. ``IMPLAUSIBLE_SUCCESS`` -- success rate is *exactly* 100% for 3 consecutive
                           days, which almost always means the failure-capture
                           path is broken rather than the system being perfect.
3. ``DURATION_OUTLIER`` -- an individual task's duration exceeds 5x the p95
                           duration recorded for its signature.
4. ``KB_STARVATION``    -- knowledge-base entry count stays at 0 for 7 days
                           while task volume exceeds 100, i.e. work is happening
                           but nothing is being retained.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import Enum
from typing import Iterable, Mapping, MutableMapping, Sequence

__all__ = [
    "AnomalyType",
    "Anomaly",
    "AnomalyDetector",
    "DetectionConfig",
    "DailyMetric",
    "TaskRecord",
]


# --------------------------------------------------------------------------- #
# Thresholds
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class DetectionConfig:
    """Tunable thresholds for every detector in the module."""

    # Rule 1: volume drop versus trailing 7-day mean.
    volume_drop_ratio: float = 0.50
    volume_baseline_days: int = 7
    volume_min_baseline: int = 3          # don't fire on a near-empty baseline

    # Rule 2: consecutive days of exactly-100% success.
    perfect_success_days: int = 3
    perfect_success_min_tasks: int = 1    # a day with 0 tasks is not "perfect"

    # Rule 3: per-signature duration outlier multiplier.
    duration_outlier_multiplier: float = 5.0
    duration_p95_min_samples: int = 20    # p95 is meaningless on tiny samples

    # Rule 4: KB starvation window.
    kb_starvation_days: int = 7
    kb_starvation_min_tasks: int = 100

    def validate(self) -> None:
        if not 0.0 < self.volume_drop_ratio < 1.0:
            raise ValueError("volume_drop_ratio must be in the open interval (0, 1)")
        if self.volume_baseline_days < 1:
            raise ValueError("volume_baseline_days must be >= 1")
        if self.perfect_success_days < 1:
            raise ValueError("perfect_success_days must be >= 1")
        if self.duration_outlier_multiplier <= 1.0:
            raise ValueError("duration_outlier_multiplier must be > 1.0")
        if self.kb_starvation_days < 1:
            raise ValueError("kb_starvation_days must be >= 1")


class AnomalyType(str, Enum):
    VOLUME_DROP = "volume_drop"
    IMPLAUSIBLE_SUCCESS = "implausible_success"
    DURATION_OUTLIER = "duration_outlier"
    KB_STARVATION = "kb_starvation"


@dataclass(frozen=True)
class Anomaly:
    """A single raised anomaly."""

    type: AnomalyType
    severity: str                      # "warning" | "critical"
    day: date | None
    message: str
    details: Mapping[str, object] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - display helper
        when = self.day.isoformat() if self.day else "n/a"
        return f"[{self.severity.upper()}] {self.type.value} @ {when}: {self.message}"


# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class DailyMetric:
    """Aggregated metrics for a single calendar day."""

    day: date
    task_count: int
    success_count: int
    kb_entry_count: int

    @property
    def success_rate(self) -> float:
        if self.task_count <= 0:
            return 0.0
        return self.success_count / self.task_count


@dataclass(frozen=True)
class TaskRecord:
    """A single completed task, used for duration-outlier detection."""

    task_id: str
    signature: str
    duration_seconds: float
    finished_on: date | None = None


# --------------------------------------------------------------------------- #
# Detector
# --------------------------------------------------------------------------- #

def _percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolation percentile over an already-sorted-ish sequence."""
    if not values:
        raise ValueError("percentile of an empty sequence is undefined")
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] * (1.0 - frac) + ordered[high] * frac)


class AnomalyDetector:
    """Stateful detector operating on a chronological metric history."""

    def __init__(self, config: DetectionConfig | None = None) -> None:
        self.config = config or DetectionConfig()
        self.config.validate()
        self._history: list[DailyMetric] = []
        self._durations: dict[str, list[float]] = {}

    # -- ingestion ---------------------------------------------------------- #

    def observe(self, metric: DailyMetric) -> None:
        """Append a day's metrics, keeping the history sorted by day."""
        if metric.task_count < 0 or metric.success_count < 0:
            raise ValueError("task_count and success_count must be non-negative")
        if metric.success_count > metric.task_count:
            raise ValueError("success_count cannot exceed task_count")
        if metric.kb_entry_count < 0:
            raise ValueError("kb_entry_count must be non-negative")

        if self._history and metric.day <= self._history[-1].day:
            self._history.sort(key=lambda m: m.day)
        self._history.append(metric)

    def observe_tasks(self, tasks: Iterable[TaskRecord]) -> None:
        """Feed individual tasks so per-signature duration baselines build up."""
        for task in tasks:
            if task.duration_seconds < 0:
                raise ValueError(f"negative duration for task {task.task_id!r}")
            self._durations.setdefault(task.signature, []).append(
                float(task.duration_seconds)
            )

    def signature_p95(self, signature: str) -> float | None:
        samples = self._durations.get(signature)
        if not samples or len(samples) < self.config.duration_p95_min_samples:
            return None
        return _percentile(samples, 0.95)

    # -- detection ---------------------------------------------------------- #

    def detect(self) -> list[Anomaly]:
        """Run every detector over the observed history and return anomalies."""
        anomalies: list[Anomaly] = []
        anomalies.extend(self._detect_volume_drop())
        anomalies.extend(self._detect_implausible_success())
        anomalies.extend(self._detect_duration_outliers())
        anomalies.extend(self._detect_kb_starvation())
        return anomalies

    def detect_for_day(
        self,
        day: date,
        tasks: Sequence[TaskRecord] = (),
        *,
        recompute_baselines: bool = True,
    ) -> list[Anomaly]:
        """Run detectors scoped to a single day (used by the daily job)."""
        if recompute_baselines:
            self.observe_tasks(tasks)
        return [a for a in self.detect() if a.day in (None, day)]

    # -- rule 1: volume drop ------------------------------------------------ #

    def _detect_volume_drop(self) -> list[Anomaly]:
        cfg = self.config
        out: list[Anomaly] = []
        for index in range(len