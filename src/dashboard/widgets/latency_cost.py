"""Daily operations panel, rollup aggregations, and alert rules.

Panels
------
- Latency & Cost Distribution: p50/p90/p99 duration per task_type plus daily
  token/cost spend with a 7-day rolling trend line.
- Slowest 10 Tasks Today: clickable table of task_id, type, duration, cost that
  deep-links to the full trace.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence

TRACE_BASE_URL = "/traces"


# --------------------------------------------------------------------------
# Rollup aggregations
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Percentiles:
    """Duration percentiles grouped by a categorical key."""

    metric: str = "duration_ms"
    by: str = "task_type"
    q: Sequence[float] = (50, 90, 99)

    def spec(self) -> Dict[str, Any]:
        return {
            "op": "percentiles",
            "metric": self.metric,
            "by": self.by,
            "q": list(self.q),
        }


@dataclass(frozen=True)
class Sum:
    """Additive rollup over a numeric column."""

    metric: str

    def spec(self) -> Dict[str, Any]:
        return {"op": "sum", "metric": self.metric}


@dataclass(frozen=True)
class RollingMean:
    """Rolling window used for trend lines."""

    metric: str
    window_days: int = 7

    def spec(self) -> Dict[str, Any]:
        return {"op": "rolling_mean", "metric": self.metric, "window": self.window_days}


DAILY_ROLLUP_AGGREGATIONS: List[Dict[str, Any]] = [
    Percentiles(by="task_type", q=[50, 90, 99]).spec(),
    Sum("cost_tokens").spec(),
    Sum("duration_ms").spec(),
    Sum("task_count").spec(),
    RollingMean("cost_tokens", window_days=7).spec(),
    RollingMean("duration_ms", window_days=7).spec(),
]


# --------------------------------------------------------------------------
# Widgets
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Widget:
    id: str
    title: str
    kind: str
    span: int = 6
    query: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "span": self.span,
            "query": self.query,
        }


LATENCY_COST_WIDGET = Widget(
    id="latency_cost_distribution",
    title="Latency & Cost Distribution",
    kind="distribution+timeseries",
    span=8,
    query={
        "percentiles": {"metric": "duration_ms", "by": "task_type", "q": [50, 90, 99]},
        "bars": {"metric": "cost_tokens", "group_by": "task_type"},
        "trend": {"metric": "cost_tokens", "rolling": 7},
        "secondary_axis": {"metric": "duration_ms", "rolling": 7},
    },
)

SLOWEST_TODAY_WIDGET = Widget(
    id="slowest_10_today",
    title="Slowest 10 Tasks Today",
    kind="table",
    span=4,
    query={
        "sort": {"metric": "duration_ms", "dir": "desc"},
        "limit": 10,
        "columns": ["task_id", "task_type", "duration_ms", "cost_tokens"],
        "link": {
            "column": "task_id",
            "href": TRACE_BASE_URL + "?task_id={task_id}",
            "target": "_blank",
        },
    },
)


# --------------------------------------------------------------------------
# Daily panel
# --------------------------------------------------------------------------

DAILY_PANEL_WIDGETS: List[Widget] = [
    LATENCY_COST_WIDGET,
    SLOWEST_TODAY_WIDGET,
]


def render_daily_panel() -> Dict[str, Any]:
    return {
        "panel": "daily",
        "rollup": {"aggregations": DAILY_ROLLUP_AGGREGATIONS},
        "widgets": [w.to_dict() for w in DAILY_PANEL_WIDGETS],
    }


# --------------------------------------------------------------------------
# Alert rules
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AlertRule:
    id: str
    title: str
    condition: str
    threshold: float
    baseline: str
    window_days: int = 7
    severity: str = "warning"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "condition": self.condition,
            "threshold": self.threshold,
            "baseline": self.baseline,
            "window_days": self.window_days,
            "severity": self.severity,
        }


P95_SPIKE_RULE = AlertRule(
    id="p95_duration_spike",
    title="p95 duration up >40% vs 7-day median",
    condition="p95(duration_ms) > 1.40 * median_7d(p95(duration_ms))",
    threshold=0.40,
    baseline="median_7d",
)

COST_RISE_FLAT_VOLUME_RULE = AlertRule(
    id="daily_cost_rise_flat_volume",
    title="Daily cost up >25% at flat volume",
    condition=(
        "sum(cost_tokens) > 1.25 * median_7d(sum(cost_tokens)) "
        "AND abs(sum(task_count) / median_7d(sum(task_count)) - 1) <= 0.05"
    ),
    threshold=0.25,
    baseline="median_7d",
    volume_tolerance=0.05,
)

ALERT_RULES: List[AlertRule] = [P95_SPIKE_RULE, COST_RISE_FLAT_VOLUME_RULE]


def alert_rules_spec() -> List[Dict[str, Any]]:
    return [r.to_dict() for r in ALERT_RULES]