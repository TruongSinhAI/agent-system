```python
"""Dashboard widget: KB coverage.

Renders three panels:
  1. KB growth curve over the last 30 days (entry count + total sample_count)
  2. Coverage ratio = tasks served by a KB hit / total tasks, split hit vs cold-start
  3. Top 5 highest-sample KB entries by avg grace score

Registered in the dashboard registry as ``kb_coverage`` at position
``top-right`` with a 5-minute refresh interval.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Protocol, Sequence

WIDGET_ID = "kb_coverage"
WIDGET_POSITION = "top-right"
REFRESH_INTERVAL_SECONDS = 5 * 60  # 5 minutes
GROWTH_WINDOW_DAYS = 30
TOP_N_ENTRIES = 5


# --------------------------------------------------------------------------
# Data access protocol
# --------------------------------------------------------------------------


class KBStore(Protocol):
    """Minimal read surface the widget needs from the knowledge base."""

    def entries_since(self, since: datetime) -> Sequence[Mapping[str, Any]]: ...

    def all_entries(self) -> Sequence[Mapping[str, Any]]: ...

    def tasks_since(self, since: datetime) -> Sequence[Mapping[str, Any]]: ...


# --------------------------------------------------------------------------
# Panel models
# --------------------------------------------------------------------------


@dataclass
class GrowthPoint:
    day: str
    entry_count: int
    total_sample_count: int


@dataclass
class CoverageSplit:
    tasks_served_by_hit: int
    cold_start_tasks: int
    total_tasks: int

    @property
    def coverage_ratio(self) -> float:
        if not self.total_tasks:
            return 0.0
        return self.tasks_served_by_hit / self.total_tasks

    @property
    def cold_start_ratio(self) -> float:
        if not self.total_tasks:
            return 0.0
        return self.cold_start_tasks / self.total_tasks


@dataclass
class TopEntry:
    entry_id: str
    label: str
    sample_count: int
    avg_grace_score: float


@dataclass
class KBWidgetPayload:
    growth: List[GrowthPoint] = field(default_factory=list)
    coverage: CoverageSplit = field(
        default_factory=lambda: CoverageSplit(0, 0, 0)
    )
    top_entries: List[TopEntry] = field(default_factory=list)
    generated_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )


# --------------------------------------------------------------------------
# Panel builders
# --------------------------------------------------------------------------


def build_growth_curve(
    store: KBStore, now: datetime | None = None
) -> List[GrowthPoint]:
    """Entry count and total sample_count per day for the last 30 days."""
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=GROWTH_WINDOW_DAYS)

    buckets: Dict[str, GrowthPoint] = {}
    for offset in range(GROWTH_WINDOW_DAYS + 1):
        day = (start + timedelta(days=offset)).date().isoformat()
        buckets[day] = GrowthPoint(day=day, entry_count=0, total_sample_count=0)

    for entry in store.entries_since(start):
        created = entry.get("created_at")
        if not isinstance(created, datetime):
            continue
        day = created.astimezone(timezone.utc).date().isoformat()
        point = buckets.get(day)
        if point is None:
            continue
        point.entry_count += 1
        point.total_sample_count += int(entry.get("sample_count", 0) or 0)

    return [buckets[key] for key in sorted(buckets)]


def build_coverage_split(
    store: KBStore, now: datetime | None = None
) -> CoverageSplit:
    """Coverage ratio = tasks served by a KB hit / total tasks."""
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=GROWTH_WINDOW_DAYS)

    served = 0
    cold = 0
    for task in store.tasks_since(start):
        if task.get("kb_hit"):
            served += 1
        else:
            cold += 1

    return CoverageSplit(
        tasks_served_by_hit=served,
        cold_start_tasks=cold,
        total_tasks=served + cold,
    )


def build_top_entries(store: KBStore, limit: int = TOP_N_ENTRIES) -> List[TopEntry]:
    """Top N KB entries by sample_count, ranked by avg grace score."""
    ranked: List[TopEntry] = []
    for entry in store.all_entries():
        scores = [float(s) for s in entry.get("grace_scores", []) or []]
        if not scores:
            continue
        ranked.append(
            TopEntry(
                entry_id=str(entry.get("id", "")),
                label=str(entry.get("label", entry.get("id", ""))),
                sample_count=int(entry.get("sample_count", 0) or 0),
                avg_grace_score=sum(scores) / len(scores),
            )
        )

    ranked.sort(key=lambda e: (e.sample_count, e.avg_grace_score), reverse=True)
    return ranked[:limit]


def build_payload(store: KBStore, now: datetime | None = None) -> KBWidgetPayload:
    now = now or datetime.now(timezone.utc)
    return KBWidgetPayload(
        growth=build_growth_curve(store, now),
        coverage=build_coverage_split(store, now),
        top_entries=build_top_entries(store),
        generated_at=now,
    )


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def render(payload: KBWidgetPayload) -> str:
    cov = payload.coverage
    lines: List[str] = [
        "KB Coverage",
        f"generated {payload.generated_at.isoformat(timespec='seconds')}",
        "",
        f"[growth] last {GROWTH_WINDOW_DAYS} days",
    ]
    for point in payload.growth:
        lines.append(
            f"  {point.day}  entries={point.entry_count:<5} "
            f"samples={point.total_sample_count}"
        )
    lines += [
        "",
        "[coverage]",
        f"  ratio        {cov.coverage_ratio:.1%}",
        f"  hit          {cov.tasks_served_by_hit}",
        f"  cold-start   {cov.cold_start_tasks}",
        f"  total tasks  {cov.total_tasks}",
        "",
        f"[top {TOP_N_ENTRIES} by sample_count]",
    ]
    for rank, entry in enumerate(payload.top_entries, start=1):
        lines.append(
            f"  {rank}. {entry.label}  samples={entry.sample_count}  "
            f"avg_grace={entry.avg_grace_score:.2f}"
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Widget + registration
# --------------------------------------------------------------------------


class KBCoverageWidget:
    id = WIDGET_ID
    position = WIDGET_POSITION
    refresh_interval = REFRESH_INTERVAL_SECONDS

    def __init__(self, store: KBStore, registry: "DashboardRegistry") -> None:
        self.store = store
        self.registry = registry
        self._payload = build_payload(store)
        self._last_refresh = time.monotonic()

    def refresh_if_due(self) -> bool:
        if time.monotonic() - self._last_refresh < self.refresh_interval:
            return False
        self._payload = build_payload(self.store)
        self._last_refresh = time.monotonic()
        return True

    def render(self) -> str:
        return render(self._payload)


@dataclass
class DashboardRegistry:
    _widgets: Dict[str, KBCoverageWidget] = field(default_factory=dict)

    def register(
        self, widget_id: str, widget: KBCoverageWidget, position: str
    ) -> None:
        self._widgets[widget_id] = widget
        widget.position = position

    def refresh_all(self) -> None:
        for widget in self._widgets.values():
            widget.refresh_if_due()


def register_kb_coverage(store: KBStore, registry: DashboardRegistry) -> KBCoverageWidget:
    widget = KBCoverageWidget(store, registry)
    registry.register(WIDGET_ID, widget, WIDGET_POSITION)
    return widget
```