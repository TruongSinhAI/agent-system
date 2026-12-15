"""30-day rolling health widget.

Renders four sparklines (verified success rate, p95 task duration,
tasks-per-task_type mix, knowledge base entry growth), a red-flag banner
that fires when any series deviates more than 2 sigma from its 30-day mean,
and a knowledge-velocity counter (KB entries added per day).

The same payload is exposed at GET /metrics/health for external alerting.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence

WINDOW_DAYS = 30
SIGMA_THRESHOLD = 2.0
SPARKLINE_WIDTH = 220
SPARKLINE_HEIGHT = 32

SERIES_KEYS = (
    "verified_success_rate",
    "p95_task_duration",
    "task_type_mix",
    "kb_entry_growth",
)


# --------------------------------------------------------------------------
# statistics helpers
# --------------------------------------------------------------------------
def mean(series: Sequence[float]) -> float:
    return statistics.fmean(series) if series else 0.0


def stdev(series: Sequence[float]) -> float:
    return statistics.pstdev(series) if len(series) > 1 else 0.0


def sigma_deviation(series: Sequence[float]) -> float:
    """Distance of the most recent point from the window mean, in sigma."""
    if not series:
        return 0.0
    sd = stdev(series)
    if sd == 0.0:
        return 0.0
    return abs(series[-1] - mean(series)) / sd


def is_flagged(series: Sequence[float]) -> bool:
    return sigma_deviation(series) > SIGMA_THRESHOLD


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------
@dataclass
class HealthSeries:
    key: str
    label: str
    unit: str
    points: List[float] = field(default_factory=list)

    @property
    def latest(self) -> Optional[float]:
        return self.points[-1] if self.points else None

    @property
    def mean(self) -> float:
        return mean(self.points)

    @property
    def stdev(self) -> float:
        return stdev(self.points)

    @property
    def sigma(self) -> float:
        return sigma_deviation(self.points)

    @property
    def flagged(self) -> bool:
        return is_flagged(self.points)


@dataclass
class HealthSnapshot:
    as_of: date
    window_days: int
    series: Dict[str, HealthSeries]
    task_type_mix: Dict[str, List[float]]
    kb_entries_added: int
    knowledge_velocity: float

    def flagged_series(self) -> List[HealthSeries]:
        return [s for s in self.series.values() if s.flagged]

    def to_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "window_days": self.window_days,
            "sigma_threshold": SIGMA_THRESHOLD,
            "series": {
                key: {
                    "label": s.label,
                    "unit": s.unit,
                    "latest": s.latest,
                    "mean": round(s.mean, 6),
                    "stdev": round(s.stdev, 6),
                    "sigma_deviation": round(s.sigma, 4),
                    "flagged": s.flagged,
                    "points": list(s.points),
                }
                for key, s in self.series.items()
            },
            "task_type_mix": {k: list(v) for k, v in self.task_type_mix.items()},
            "knowledge_velocity": round(self.knowledge_velocity, 4),
            "kb_entries_added": self.kb_entries_added,
            "red_flags": [s.key for s in self.flagged_series()],
        }


# --------------------------------------------------------------------------
# snapshot construction
# --------------------------------------------------------------------------
def build_snapshot(
    *,
    as_of: date,
    daily_success_rate: Sequence[float],
    daily_p95_duration: Sequence[float],
    daily_tasks_by_type: Dict[str, Sequence[float]],
    daily_kb_entries: Sequence[int],
) -> HealthSnapshot:
    def trim(seq):
        return list(seq)[-WINDOW_DAYS:]

    success = trim(daily_success_rate)
    p95 = trim(daily_p95_duration)
    kb = trim(daily_kb_entries)

    mix = {t: list(v)[-WINDOW_DAYS:] for t, v in daily_tasks_by_type.items()}

    days = max(1, len(kb))
    velocity = sum(kb) / days

    return HealthSnapshot(
        as_of=as_of,
        window_days=WINDOW_DAYS,
        series={
            "verified_success_rate": HealthSeries(
                "verified_success_rate", "Verified success rate", "ratio"
            ),
            "p95_task_duration": HealthSeries(
                "p95_task_duration", "p95 task duration", "seconds"
            ),
            "task_type_mix": HealthSeries(
                "task_type_mix", "Tasks per task_type", "count"
            ),
            "kb_entry_growth": HealthSeries(
                "kb_entry_growth", "KB entry growth", "entries/day"
            ),
        },
        task_type_mix=mix,
        kb_entries_added=sum(kb),
        knowledge_velocity=velocity,
    )


def attach_points(snapshot: HealthSnapshot, snapshot_source: dict) -> None:
    """Populate series points from a raw daily-record mapping."""
    snapshot.series["verified_success_rate"].points = list(
        snapshot_source["verified_success_rate"]
    )
    snapshot.series["p95_task_duration"].points = list(
        snapshot_source["p95_task_duration"]
    )
    snapshot.series["kb_entry_growth"].points = [
        float(x) for x in snapshot_source["kb_entries"]
    ]
    for task_type, points in snapshot_source["tasks_by_type"].items():
        snapshot.task_type_mix.setdefault(task_type, list(points))
    total = [
        sum(values)
        for values in zip(*snapshot.task_type_mix.values())
    ]
    snapshot.series["task_type_mix"].points = [float(x) for x in total]


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def sparkline(points: Sequence[float], flagged: bool = False) -> str:
    if not points:
        return '<svg class="spark spark--empty" width="%d" height="%d"></svg>' % (
            SPARKLINE_WIDTH,
            SPARKLINE_HEIGHT,
        )
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1.0
    n = len(points)
    step = SPARKLINE_WIDTH / max(1, n - 1)
    coords = [
        (i * step, SPARKLINE_HEIGHT - ((p - lo) / span) * (SPARKLINE_HEIGHT - 4) - 2)
        for i, p in enumerate(points)
    ]
    path = " ".join(
        "%s%.2f,%.2f" % ("M" if i == 0 else "L", x, y) for i, (x, y) in enumerate(coords)
    )
    stroke = "#c0392b" if flagged else "#2f6fb2"
    cls = "spark spark--flag" if flagged else "spark"
    return (
        '<svg class="%s" width="%d" height="%d" viewBox="0 0 %d %d">'
        '<path d="%s" fill="none" stroke="%s" stroke-width="1.5"/></svg>'
        % (cls, SPARKLINE_WIDTH, SPARKLINE_HEIGHT, SPARKLINE_WIDTH, SPARKLINE_HEIGHT, path, stroke)
    )


def red_flag_banner(snapshot: HealthSnapshot) -> str:
    flagged = snapshot.flagged_series()
    if not flagged: