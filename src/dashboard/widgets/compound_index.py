"""Compounding Index: knowledge-base growth telemetry, dashboard widget, and daily report.

Provides:
  * ``CompoundingIndex`` -- collects per-day counters and exposes the four headline
    ratios plus 14-day sparklines.
  * ``render_dashboard`` -- the "Compounding Index" dashboard widget.
  * ``report daily`` CLI -- prints knowledge entries added today, candidate promotion
    rate, average retrieval hits per task, suspicious-task ratio, a 14-day sparkline
    for each, and a single headline sentence.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

SPARKLINE_WINDOW = 14
SPARKLINE_RAMP = " .:-=+*#%@"


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
@dataclass
class DayMetrics:
    """Raw counters for a single day."""

    entries_added: int = 0
    candidates_evaluated: int = 0
    candidates_promoted: int = 0
    tasks: int = 0
    retrieval_hits: int = 0
    suspicious_tasks: int = 0
    total_entries: int = 0  # running knowledge-base size at end of day

    def merge(self, other: "DayMetrics") -> "DayMetrics":
        return DayMetrics(
            entries_added=self.entries_added + other.entries_added,
            candidates_evaluated=self.candidates_evaluated + other.candidates_evaluated,
            candidates_promoted=self.candidates_promoted + other.candidates_promoted,
            tasks=self.tasks + other.tasks,
            retrieval_hits=self.retrieval_hits + other.retrieval_hits,
            suspicious_tasks=self.suspicious_tasks + other.suspicious_tasks,
            total_entries=other.total_entries or self.total_entries,
        )


@dataclass
class CompoundingIndex:
    """Per-day knowledge-base telemetry with derived compounding ratios."""

    days: Dict[str, DayMetrics] = field(default_factory=dict)

    # -- collection -------------------------------------------------------- #
    def record(self, day: str, metrics: DayMetrics) -> None:
        existing = self.days.get(day)
        self.days[day] = metrics if existing is None else existing.merge(metrics)

    @classmethod
    def from_json(cls, path: Path) -> "CompoundingIndex":
        raw = json.loads(Path(path).read_text())
        idx = cls()
        for day, blob in raw.get("days", {}).items():
            idx.days[day] = DayMetrics(**blob)
        return idx

    def to_json(self, path: Path) -> None:
        Path(path).write_text(
            json.dumps({"days": {d: asdict(m) for d, m in sorted(self.days.items())}}, indent=2)
        )

    # -- derived series ---------------------------------------------------- #
    def _sorted_days(self) -> List[str]:
        return sorted(self.days)

    def series(self, key: str, window: int = SPARKLINE_WINDOW) -> List[float]:
        days = self._sorted_days()[-window:]
        return [getattr(self.days[d], key) for d in days]

    def entries_added_series(self, window: int = SPARKLINE_WINDOW) -> List[int]:
        return self.series("entries_added", window)

    def promotion_rate_series(self, window: int = SPARKLINE_WINDOW) -> List[float]:
        return [
            (m.candidates_promoted / m.candidates_evaluated) if m.candidates_evaluated else 0.0
            for m in (self.days[d] for d in self._sorted_days()[-window:])
        ]

    def hits_per_task_series(self, window: int = SPARKLINE_WINDOW) -> List[float]:
        return [
            (m.retrieval_hits / m.tasks) if m.tasks else 0.0
            for m in (self.days[d] for d in self._sorted_days()[-window:])
        ]

    def suspicious_ratio_series(self, window: int = SPARKLINE_WINDOW) -> List[float]:
        return [
            (m.suspicious_tasks / m.tasks) if m.tasks else 0.0
            for m in (self.days[d] for d in self._sorted_days()[-window:])
        ]

    # -- headline numbers -------------------------------------------------- #
    def today(self) -> DayMetrics:
        days = self._sorted_days()
        return self.days[days[-1]] if days else DayMetrics()

    def entries_added_today(self) -> int:
        return self.today().entries_added

    def candidate_promotion_rate(self) -> float:
        m = self.today()
        return (m.candidates_promoted / m.candidates_evaluated) if m.candidates_evaluated else 0.0

    def average_retrieval_hits_per_task(self) -> float:
        m = self.today()
        return (m.retrieval_hits / m.tasks) if m.tasks else 0.0

    def suspicious_task_ratio(self) -> float:
        m = self.today()
        return (m.suspicious_tasks / m.tasks) if m.tasks else 0.0

    def first_entry_count(self) -> int:
        days = self._sorted_days()
        return self.days[days[0]].total_entries if days else 0

    def current_entry_count(self) -> int:
        return self.today().total_entries

    def headline(self) -> str:
        start, end = self.first_entry_count(), self.current_entry_count()
        hits = self.average_retrieval_hits_per_task()
        hit_tasks = sum(1 for h in self.hits_per_task_series(1) if h > 0)
        pct = round(self.candidate_promotion_rate() * 100)
        return (
            f"Knowledge base grew {start} -> {end} entries; "
            f"{pct}% of tasks now hit a cached pattern "
            f"({hits:.2f} hits/task today, {hit_tasks and 'yes' or 'no'} cache activity)."
        )


# --------------------------------------------------------------------------- #
# Sparklines
# --------------------------------------------------------------------------- #
def sparkline(values: Sequence[float], window: int = SPARKLINE_WINDOW) -> str:
    vals = list(values)[-window:]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    span = hi - lo
    out = []
    for v in vals:
        if span <= 0:
            out.append(SPARKLINE_RAMP[len(SPARKLINE_RAMP) // 2])
        else:
            pos = int((v - lo) / span * (len(SPARKLINE_RAMP) - 1))
            out.append(SPARKLINE_RAMP[pos])
    return "".join(out)


def pct(x: float) -> str:
    return f"{x * 100:.0f}%"


# --------------------------------------------------------------------------- #
# Dashboard widget
# --------------------------------------------------------------------------- #
WIDGET_TITLE = "Compounding Index"


def render_dashboard(index: CompoundingIndex, width: int = 62) -> str:
    """Render the 'Compounding Index' dashboard widget as plain text."""
    bar = "=" * width
    rows = [
        (
            "Entries added today",
            str(index.entries_added_today()),
            sparkline(index.entries_added_series()),
        ),
        (
            "Candidate promotion rate",
            pct(index.candidate_promotion_rate()),
            sparkline(index.promotion_rate_series()),
        ),
        (
            "Avg retrieval hits / task",
            f"{index.average_retrieval_hits_per_task():.2f}",
            sparkline(index.hits_per_task_series()),
        ),
        (
            "Suspicious-task ratio",
            pct(index.suspicious_task_ratio()),
            sparkline(index.suspicious_ratio_series()),
        ),
    ]
    lines = [bar, f" {WIDGET_TITLE}  (last {SPARKLINE_WINDOW} days)", bar]
    for label, value, spark in rows:
        lines.append(f" {label:<26}{value:>8}  {spark}")
    lines.append(bar)
    lines.append(f" {index.headline()}")
    lines.append(bar)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _demo_index() -> CompoundingIndex:
    """Deterministic sample data used when no store is supplied."""
    idx = CompoundingIndex()
    total = 0
    for i in range(SPARKLINE_WINDOW):
