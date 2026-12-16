```python
"""DigestAgent — scheduled aggregation and reporting over the task ledger.

Schedule (cron):
    0 6  * * *      daily at 06:00
    0 18 * * FRI    Fridays at 18:00

Each run aggregates the most recent window of tasks, computes per-type success
rate and duration trend against the prior window, extracts the top-3
knowledge-base misses, and writes:

    reports/digest-YYYY-MM-DD.md   full markdown report
    reports/latest.md              one-line summary (overwritten)

The report carries a 'Proposed rule' section that emits a candidate
``rule_update`` for every task_type whose p95 duration rose more than 25%
week-over-week.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Sequence

CRON_SCHEDULE = ("0 6 * * *", "0 18 * * FRI")
WINDOW_DAYS = 7
P95_RISE_THRESHOLD = 0.25
TOP_MISSES = 3
REPORT_DIR = Path("reports")


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Task:
    task_id: str
    task_type: str
    started_at: datetime
    duration_s: float
    succeeded: bool
    kb_entry: str | None = None


@dataclass
class TypeStats:
    task_type: str
    count: int
    successes: int
    success_rate: float
    p95_s: float
    median_s: float
    prior_p95_s: float | None = None
    trend_pct: float | None = None


@dataclass
class RuleUpdate:
    task_type: str
    field: str
    old_value: float
    new_value: float
    reason: str

    def as_dict(self) -> dict:
        return {
            "kind": "rule_update",
            "task_type": self.task_type,
            "field": self.field,
            "old_value": round(self.old_value, 3),
            "new_value": round(self.new_value, 3),
            "reason": self.reason,
        }


@dataclass
class Digest:
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    total_tasks: int
    per_type: list[TypeStats]
    misses: list[tuple[str, int]]
    proposed_rules: list[RuleUpdate] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def p95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return ordered[idx]


def median(values: Sequence[float]) -> float:
    return statistics.median(values) if values else 0.0


def pct_change(new: float, old: float) -> float | None:
    if old <= 0:
        return None
    return (new - old) / old


# --------------------------------------------------------------------------- #
# Agent
# --------------------------------------------------------------------------- #
class DigestAgent:
    def __init__(
        self,
        tasks: Iterable[Task],
        *,
        kb_entries: Iterable[str] = (),
        report_dir: Path = REPORT_DIR,
        window_days: int = WINDOW_DAYS,
    ) -> None:
        self._tasks = list(tasks)
        self._kb_entries = {e.lower() for e in kb_entries}
        self._report_dir = Path(report_dir)
        self._window_days = window_days

    # -- scheduling -------------------------------------------------------- #
    @staticmethod
    def cron_expressions() -> tuple[str, str]:
        return CRON_SCHEDULE

    def should_run(self, now: datetime) -> bool:
        """06:00 every day, or 18:00 on Friday."""
        return (now.hour, now.minute) == (6, 0) or (
            (now.hour, now.minute) == (18, 0) and now.weekday() == 4
        )

    # -- aggregation ------------------------------------------------------- #
    def build(self, now: datetime) -> Digest:
        window_end = now
        window_start = now - timedelta(days=self._window_days)
        prior_start = window_start - timedelta(days=self._window_days)

        current = [
            t for t in self._tasks if window_start <= t.started_at < window_end
        ]
        prior = [
            t
            for t in self._tasks if prior_start <= t.started_at < window_start
        ]

        per_type: list[TypeStats] = []
        for task_type in sorted({t.task_type for t in current}):
            cur = [t for t in current if t.task_type == task_type]
            old = [t for t in prior if t.task_type == task_type]
            cur_durs = [t.duration_s for t in cur]
            old_p95 = p95([t.duration_s for t in old]) if old else None
            cur_p95 = p95(cur_durs)
            per_type.append(
                TypeStats(
                    task_type=task_type,
                    count=len(cur),
                    successes=sum(1 for t in cur if t.succeeded),
                    success_rate=(
                        sum(1 for t in cur if t.succeeded) / len(cur) if cur else 0.0
                    ),
                    p95_s=cur_p95,
                    median_s=median(cur_durs),
                    prior_p95_s=old_p95,
                    trend_pct=pct_change(cur_p95, old_p95) if old_p95 else None,
                )
            )

        misses = self._top_misses(current)
        rules = self._propose_rules(per_type)

        return Digest(
            generated_at=now,
            window_start=window_start,
            window_end=window_end,
            total_tasks=len(current),
            per_type=per_type,
            misses=misses,
            proposed_rules=rules,
        )

    def _top_misses(self, tasks: Sequence[Task]) -> list[tuple[str, int]]:
        counts: dict[str, int] = {}
        for t in tasks:
            if not t.kb_entry or t.kb_entry.lower() not in self._kb_entries:
                counts[t.task_type] = counts.get(t.task_type, 0) + 1
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return ranked[:TOP_MISSES]

    def _propose_rules(self, per_type: Sequence[TypeStats]) -> list[RuleUpdate]:
        rules: list[RuleUpdate] = []
        for st in per_type:
            if st.trend_pct is None or st.prior_p95_s is None:
                continue
            if st.trend_pct > P95_RISE_THRESHOLD:
                rules.append(
                    RuleUpdate(
                        task_type=st.task_type,
                        field="p95_duration_s",
                        old_value=st.prior_p95_s,
                        new_value=st.p95_s,
                        reason=(
                            f"p95 duration rose {st.trend_pct:.0%} "
                            f"week-over-week (>{P95_RISE_THRESHOLD:.0%})"
                        ),
                    )
                )
        return rules

    # -- rendering --------------------------------------------------------- #
    def render(self, d: Digest) -> str:
        lines = [
            f"# Digest — {d.generated_at:%Y-%m-%d}",
            "",
            f"Window: {d.window_start:%Y-%m-%d %H:%M} → "
            f"{d.window_end:%Y-%m-%d %H:%M} ({d.total_tasks} tasks)",
            "",
            "## Per-type success rate",
            "",
            "| task_type | tasks | success_rate