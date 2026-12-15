```python
"""Dashboard widget: KnowledgeCoverageWidget.

Renders knowledge-base coverage metrics on the operations dashboard:

1. Total KB entry count plus a 7-day growth sparkline.
2. Top 5 ``task_types`` by volume with a coverage ratio defined as
   ``entries_with_signature / tasks_of_that_type``.
3. A red alert banner when the KB is empty (total entries == 0) or when any
   task_type with >50 daily volume has 0% coverage.

The widget is registered in the dashboard widget registry and its rendered
summary is included in the daily digest email/summary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, List, Optional, Protocol, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

WIDGET_ID = "knowledge_coverage"
WIDGET_TITLE = "Knowledge Coverage"
SPARKLINE_DAYS = 7
TOP_N_TASK_TYPES = 5
HIGH_VOLUME_THRESHOLD = 50  # daily tasks; above this, 0% coverage is an alert
SPARKLINE_BARS = "▁▂▃▄▅▆▇█"


# --------------------------------------------------------------------------
# Data access protocol (implemented by the KB / task-store adapters)
# --------------------------------------------------------------------------


class KnowledgeCoverageStore(Protocol):
    def kb_entry_count(self) -> int: ...

    def kb_entry_counts_last_days(self, days: int) -> List[int]: ...

    def task_type_volumes(self, days: int = 1) -> Dict[str, int]: ...

    def entries_with_signature_by_task_type(self) -> Dict[str, int]: ...


# --------------------------------------------------------------------------
# Value objects
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskTypeCoverage:
    task_type: str
    volume: int
    entries_with_signature: int

    @property
    def coverage_ratio(self) -> float:
        if self.volume <= 0:
            return 0.0
        return min(1.0, self.entries_with_signature / self.volume)

    @property
    def coverage_pct(self) -> str:
        return f"{self.coverage_ratio * 100:.0f}%"

    @property
    def is_uncovered_high_volume(self) -> bool:
        return self.volume > HIGH_VOLUME_THRESHOLD and self.entries_with_signature == 0


@dataclass
class KnowledgeCoverageData:
    total_entries: int
    growth_series: List[int]
    task_types: List[TaskTypeCoverage] = field(default_factory=list)

    @property
    def growth_delta(self) -> int:
        if len(self.growth_series) < 2:
            return 0
        return self.growth_series[-1] - self.growth_series[0]

    @property
    def alerts(self) -> List[str]:
        out: List[str] = []
        if self.total_entries == 0:
            out.append("Knowledge base is empty — no entries captured yet.")
        for tc in self.task_types:
            if tc.is_uncovered_high_volume:
                out.append(
                    f"{tc.task_type}: {tc.volume} tasks/day with 0% coverage "
                    f"(no signed entries)."
                )
        return out


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def sparkline(values: Sequence[int]) -> str:
    """Render an int sequence as a compact unicode sparkline."""
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = hi - lo
    if span == 0:
        return SPARKLINE_BARS[0] * len(values)
    scale = len(SPARKLINE_BARS) - 1
    return "".join(SPARKLINE_BARS[round((v - lo) / span * scale)] for v in values)


def collect_data(store: KnowledgeCoverageStore, today: Optional[date] = None) -> KnowledgeCoverageData:
    total = store.kb_entry_count()
    series = store.kb_entry_counts_last_days(SPARKLINE_DAYS)
    volumes = store.task_type_volumes(days=1)
    signed = store.entries_with_signature_by_task_type()

    top = sorted(volumes.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N_TASK_TYPES]
    rows = [
        TaskTypeCoverage(
            task_type=name,
            volume=vol,
            entries_with_signature=signed.get(name, 0),
        )
        for name, vol in top
    ]
    return KnowledgeCoverageData(total_entries=total, growth_series=series, task_types=rows)


# --------------------------------------------------------------------------
# Widget
# --------------------------------------------------------------------------


class KnowledgeCoverageWidget:
    """Dashboard widget rendering KB coverage metrics."""

    widget_id = WIDGET_ID
    title = WIDGET_TITLE
    refresh_seconds = 900
    default_span = 2  # grid columns on the 12-column dashboard

    def __init__(self, store: KnowledgeCoverageStore) -> None:
        self._store = store

    # -- data -------------------------------------------------------------

    def load(self) -> KnowledgeCoverageData:
        return collect_data(self._store)

    # -- rendering --------------------------------------------------------

    def render(self, data: Optional[KnowledgeCoverageData] = None) -> str:
        data = data or self.load()
        lines: List[str] = []

        if data.alerts:
            lines.append("!! RED BANNER: " + " | ".join(data.alerts))
            lines.append("")

        delta = data.growth_delta
        sign = "+" if delta > 0 else ""
        lines.append(
            f"KB entries: {data.total_entries} "
            f"({sign}{delta} over {SPARKLINE_DAYS}d) {sparkline(data.growth_series)}"
        )
        lines.append("")
        lines.append(f"Top {TOP_N_TASK_TYPES} task_types by volume:")
        lines.append(f"  {'task_type':<24}{'volume':>8}{'signed':>8}{'coverage':>10}")
        for tc in data.task_types:
            lines.append(
                f"  {tc.task_type:<24}{tc.volume:>8}{tc.entries_with_signature:>8}"
                f"{tc.coverage_pct:>10}"
            )
        if not data.task_types:
            lines.append("  (no task volume recorded)")
        return "\n".join(lines)

    def render_html(self, data: Optional[KnowledgeCoverageData] = None) -> str:
        data = data or self.load()
        rows = "".join(
            f"<tr><td>{tc.task_type}</td><td>{tc.volume}</td>"
            f"<td>{tc.entries_with_signature}</td><td>{tc.coverage_pct}</td></tr>"
            for tc in data.task_types
        )
        banner = ""
        if data.alerts:
            items = "".join(f"<li>{a}</li>" for a in data.alerts)
            banner = (
                '<div class="widget-banner widget-banner--red">'
                f"<strong>Coverage alert</strong><ul>{items}</ul></div>"
            )
        delta = data.growth_delta
        sign = "+" if delta > 0 else ""
        return (
            f'<section class="widget" id="{self.widget_id}">'
            f"<h2>{self.title}</h2>{banner}"
            f"<p>KB entries: <strong>{data.total_entries}</strong> "
            f"({sign}{delta} / {SPARKLINE_DAYS}d) "
            f"<span class=\"sparkline\">{sparkline(data.growth_series)}</span></p>"
            f"<table><thead><tr><th>task_type</th><th>volume</th>"
            f"<th>signed</th><th>coverage</th></tr></thead><tbody>{rows}</tbody></table>"
            f"</section>"
        )

    # -- digest -----------------------------------------------------------

    def digest_summary(self, data: Optional[KnowledgeCoverageData] = None) -> str:
        """One-paragraph summary used by the daily digest email/summary."""
        data = data or self.load()
        delta = data.growth_delta
        sign = "+" if delta > 0 else ""
        parts = [
            f"Knowledge coverage: {data.total_entries} entries "
            f"({sign}{delta} over {SPARKLINE_DAYS} days)."
        ]
        if data.task_types:
            best = max(data.task_types, key=lambda tc: tc.coverage_ratio)
            worst = min(data.task_types, key=lambda tc: tc.coverage_ratio)
            parts.append(
                f"Best coverage {best.task_type} {best.coverage_pct}; "
                f"lowest {worst.task_type} {worst.coverage_pct}."
           