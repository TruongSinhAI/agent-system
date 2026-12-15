```python
#!/usr/bin/env python3
"""
dashboard.py -- knowledge-base dashboard widget.

Renders a 30-day sparkline of tasks/day with overlaid p50/p95 task latency,
plus a KB-growth line (entries added vs. retired).  Also computes a
'knowledge velocity' KPI (new_entries / total_tasks) and raises a red flag
when velocity < 0.01 for 7 consecutive days.

Rendering targets:
  * CLI  -> ASCII  (python dashboard.py --dashboard)
  * Web  -> SVG    (render_svg(), or serve via --serve)
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

WINDOW_DAYS = 30          # sparkline window
VELOCITY_THRESHOLD = 0.01  # red-flag threshold
VELOCITY_RUN_DAYS = 7      # consecutive days required to trip the flag

SPARK_RAMP = " .:-=+*#%@"  # low -> high density glyphs

# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class DayStat:
    """Aggregate statistics for a single calendar day."""

    day: date
    tasks: int = 0
    latencies_ms: List[float] = field(default_factory=list)
    entries_added: int = 0
    entries_retired: int = 0

    # -- derived ---------------------------------------------------------
    @property
    def p50(self) -> float:
        return _percentile(self.latencies_ms, 50)

    @property
    def p95(self) -> float:
        return _percentile(self.latencies_ms, 95)

    @property
    def net_growth(self) -> int:
        return self.entries_added - self.entries_retired


@dataclass
class Dashboard:
    """30-day window of :class:`DayStat` plus computed KPIs."""

    stats: List[DayStat]
    velocity_series: List[float] = field(default_factory=list)
    red_flag_days: int = 0

    # -- convenience -----------------------------------------------------
    @property
    def total_tasks(self) -> int:
        return sum(s.tasks for s in self.stats)

    @property
    def total_new_entries(self) -> int:
        return sum(s.entries_added for s in self.stats)

    @property
    def velocity(self) -> float:
        """knowledge velocity = new_entries / total_tasks (window-wide)."""
        if self.total_tasks == 0:
            return 0.0
        return self.total_new_entries / self.total_tasks

    @property
    def red_flag(self) -> bool:
        return self.red_flag_days >= VELOCITY_RUN_DAYS


def _percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return float(ordered[rank])


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------


def build_dashboard(
    events: Iterable[dict],
    today: Optional[date] = None,
    window_days: int = WINDOW_DAYS,
) -> Dashboard:
    """Fold raw event dicts into a :class:`Dashboard`.

    Each event may carry: ``day`` (ISO date), ``kind`` one of
    ``task`` / ``entry_added`` / ``entry_retired``, and ``latency_ms``.
    """
    today = today or date.today()
    start = today - timedelta(days=window_days - 1)

    stats: Dict[date, DayStat] = {
        start + timedelta(days=i): DayStat(day=start + timedelta(days=i))
        for i in range(window_days)
    }

    for ev in events:
        try:
            day = date.fromisoformat(str(ev["day"]))
        except (KeyError, ValueError):
            continue
        bucket = stats.get(day)
        if bucket is None:
            continue
        kind = ev.get("kind", "task")
        if kind == "task":
            bucket.tasks += 1
            lat = ev.get("latency_ms")
            if lat is not None:
                bucket.latencies_ms.append(float(lat))
        elif kind == "entry_added":
            bucket.entries_added += 1
        elif kind == "entry_retired":
            bucket.entries_retired += 1

    ordered = [stats[d] for d in sorted(stats)]
    velocity = [
        (s.entries_added / s.tasks) if s.tasks else 0.0 for s in ordered
    ]
    red_days = _trailing_run(velocity, VELOCITY_THRESHOLD, VELOCITY_RUN_DAYS)
    return Dashboard(stats=ordered, velocity_series=velocity, red_flag_days=red_days)


def _trailing_run(series: Sequence[float], threshold: float, need: int) -> int:
    """Length of the trailing run of values strictly below ``threshold``."""
    run = 0
    for v in reversed(series):
        if v < threshold:
            run += 1
        else:
            break
    return run


# --------------------------------------------------------------------------
# ASCII rendering (CLI)
# --------------------------------------------------------------------------


def _sparkline(values: Sequence[float], width: int) -> str:
    lo, hi = (min(values), max(values)) if values else (0.0, 0.0)
    span = hi - lo
    out = []
    for v in values:
        if span <= 0:
            idx = len(SPARK_RAMP) // 2
        else:
            idx = int(((v - lo) / span) * (len(SPARK_RAMP) - 1))
        out.append(SPARK_RAMP[idx])
    return "".join(out)


def render_ascii(dash: Dashboard, width: int = 60) -> str:
    lines: List[str] = []
    bar = "-" * width

    lines.append(bar)
    lines.append(" KNOWLEDGE DASHBOARD  --  trailing %d days" % len(dash.stats))
    lines.append(bar)

    # --- tasks/day sparkline -------------------------------------------
    tasks = [float(s.tasks) for s in dash.stats]
    lines.append(" tasks/day   %s" % _sparkline(tasks, len(tasks)))
    lines.append(
        "            min=%d  max=%d  total=%d"
        % (min(tasks) if tasks else 0, max(tasks) if tasks else 0, dash.total_tasks)
    )

    # --- latency overlay (p50 / p95) ------------------------------------
    p50 = [s.p50 for s in dash.stats]
    p95 = [s.p95 for s in dash.stats]
    lines.append(" latency p50 %s" % _sparkline(p50, len(p50)))
    lines.append(" latency p95 %s" % _sparkline(p95, len(p95)))
    lines.append(
        "            p50=%.0fms  p95=%.0fms"
        % (_percentile([v for v in p50 if v], 50), max(p95) if p95 else 0.0)
    )

    # --- KB growth line --------------------------------------------------
    added = [float(s.entries_added) for s in dash.stats]
    retired = [float(s.entries_retired) for s in dash.stats]
    lines.append(" kb added    %s" % _sparkline(added, len(added)))
    lines.append(" kb retired  %s" % _sparkline(retired, len(retired)))
    net = dash.total_new_entries - sum(s.entries_retired for s in dash.stats)
    lines.append("            net growth=%+d entries" % net)

    # --- KPI -------------------------------------------------------------
    lines.append(bar)
    lines.append(
        " knowledge velocity  %.4f  (new_entries/total_tasks = %d/%d)"
        % (dash.velocity, dash.total_new_entries, dash.total_tasks)
    )
    if dash.red_flag:
        lines.append(
            " !! RED FLAG: velocity < %.2f for %d consecutive days"
            % (VELOCITY_THRESHOLD, dash.red_flag_days)
        )
    else:
        lines.append(
            "    status: ok (flag trips at < %.2f for %d days; current run %d)"
            % (VELOCITY_THRESHOLD, VELOCITY_RUN_DAYS, dash.red_flag