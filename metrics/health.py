```python
"""Near-miss telemetry for task execution.

Alongside the binary success flag, each task records:

* ``retries``                -- re-attempts of the same step
* ``self_corrections``       -- steps the agent rewrote itself
* ``tool_errors_recovered``  -- tool failures that were absorbed
* ``latency_p95``            -- 95th-percentile step latency (seconds)

Derived metric:

    health_score = 1 - (retries + tool_errors_recovered) / tasks

Alert: ``success_rate == 1.0`` and ``health_score < 0.85``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

HEALTH_SCORE_THRESHOLD = 0.85


@dataclass
class TaskRecord:
    """Telemetry for a single task."""

    task_id: str
    success: bool
    retries: int = 0
    self_corrections: int = 0
    tool_errors_recovered: int = 0
    latencies: Sequence[float] = field(default_factory=list)

    @property
    def latency_p95(self) -> float:
        if not self.latencies:
            return 0.0
        ordered = sorted(self.latencies)
        idx = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
        return ordered[idx]

    @property
    def near_misses(self) -> int:
        return self.retries + self.tool_errors_recovered


@dataclass
class TelemetrySummary:
    tasks: int
    successes: int
    retries: int
    self_corrections: int
    tool_errors_recovered: int
    latency_p95: float

    @property
    def success_rate(self) -> float:
        return self.successes / self.tasks if self.tasks else 0.0

    @property
    def health_score(self) -> float:
        if not self.tasks:
            return 1.0
        return 1 - (self.retries + self.tool_errors_recovered) / self.tasks

    @property
    def alert(self) -> bool:
        """Success rate stuck at 100% while health degrades."""
        return self.success_rate == 1.0 and self.health_score < HEALTH_SCORE_THRESHOLD


def summarize(records: Iterable[TaskRecord]) -> TelemetrySummary:
    records = list(records)
    latencies = [r.latency_p95 for r in records]
    return TelemetrySummary(
        tasks=len(records),
        successes=sum(1 for r in records if r.success),
        retries=sum(r.retries for r in records),
        self_corrections=sum(r.self_corrections for r in records),
        tool_errors_recovered=sum(r.tool_errors_recovered for r in records),
        latency_p95=max(latencies) if latencies else 0.0,
    )


def check_alert(summary: TelemetrySummary) -> str | None:
    if summary.alert:
        return (
            f"near-miss alert: success_rate={summary.success_rate:.2f} "
            f"health_score={summary.health_score:.2f} < {HEALTH_SCORE_THRESHOLD}"
        )
    return None
```