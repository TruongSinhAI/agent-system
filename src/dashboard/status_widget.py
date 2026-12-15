```python
#!/usr/bin/env python3
"""
cli.py — task-runner CLI with a `dashboard` command.

Adds a `status` dashboard widget rendering four panels:
  1. throughput sparkline of tasks/hour over 24h
  2. p50/p95 latency trend
  3. cost-per-task trend
  4. KB growth curve with hit-rate

Backed by `cli dashboard`, which serves the panels as JSON at
GET /metrics/summary, plus an `--alert` flag that fires when any
trend degrades >20% week-over-week.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Optional, Sequence

SPARK_RAMP = " .:-=+*#%@"
HOURS = 24
ALERT_THRESHOLD = 0.20  # >20% week-over-week degradation


# --------------------------------------------------------------------------
# Metrics model
# --------------------------------------------------------------------------

@dataclass
class Metrics:
    """Raw series backing the dashboard panels."""

    tasks_per_hour: List[float] = field(default_factory=list)      # len 24
    p50_latency_ms: List[float] = field(default_factory=list)      # len 24
    p95_latency_ms: List[float] = field(default_factory=list)      # len 24
    cost_per_task: List[float] = field(default_factory=list)       # len 24
    kb_growth: List[float] = field(default_factory=list)           # len 24
    hit_rate: List[float] = field(default_factory=list)            # len 24

    def __post_init__(self) -> None:
        for name in (
            "tasks_per_hour", "p50_latency_ms", "p95_latency_ms",
            "cost_per_task", "kb_growth", "hit_rate",
        ):
            series = getattr(self, name)
            if len(series) != HOURS:
                raise ValueError(f"{name} must contain exactly {HOURS} points")


def sparkline(values: Sequence[float], width: int = 40) -> str:
    """Render a unicode sparkline for `values`, downsampled to `width`."""
    if not values:
        return ""
    step = max(1, len(values) // width)
    buckets = [
        statistics.fmean(values[i:i + step])
        for i in range(0, len(values), step)
    ]
    lo, hi = min(buckets), max(buckets)
    span = hi - lo or 1.0
    return "".join(
        SPARK_RAMP[min(len(SPARK_RAMP) - 1, int((b - lo) / span * (len(SPARK_RAMP) - 1)))]
        for b in buckets
    )


def slope_pct_change(series: Sequence[float]) -> float:
    """Week-over-week style change: last 12h mean vs. prior 12h mean."""
    half = len(series) // 2
    if half == 0:
        return 0.0
    prior = statistics.fmean(series[:half]) or 1e-9
    recent = statistics.fmean(series[half:])
    return (recent - prior) / abs(prior)


# --------------------------------------------------------------------------
# Panel builders
# --------------------------------------------------------------------------

def panel_throughput(m: Metrics) -> Dict:
    return {
        "id": "throughput",
        "title": "Throughput (tasks/hour, 24h)",
        "sparkline": sparkline(m.tasks_per_hour),
        "current": m.tasks_per_hour[-1],
        "mean": statistics.fmean(m.tasks_per_hour),
        "series": m.tasks_per_hour,
        "wow_change": slope_pct_change(m.tasks_per_hour),
    }


def panel_latency(m: Metrics) -> Dict:
    return {
        "id": "latency",
        "title": "Latency trend (p50 / p95)",
        "sparkline_p50": sparkline(m.p50_latency_ms),
        "sparkline_p95": sparkline(m.p95_latency_ms),
        "p50_current": m.p50_latency_ms[-1],
        "p95_current": m.p95_latency_ms[-1],
        "p50_series": m.p50_latency_ms,
        "p95_series": m.p95_latency_ms,
        "wow_change": max(
            slope_pct_change(m.p50_latency_ms),
            slope_pct_change(m.p95_latency_ms),
        ),
    }


def panel_cost(m: Metrics) -> Dict:
    return {
        "id": "cost",
        "title": "Cost per task",
        "sparkline": sparkline(m.cost_per_task),
        "current": m.cost_per_task[-1],
        "mean": statistics.fmean(m.cost_per_task),
        "series": m.cost_per_task,
        "wow_change": slope_pct_change(m.cost_per_task),
    }


def panel_storage(m: Metrics) -> Dict:
    return {
        "id": "storage",
        "title": "KB growth curve with hit-rate",
        "sparkline": sparkline(m.kb_growth),
        "sparkline_hit_rate": sparkline(m.hit_rate),
        "kb_current": m.kb_growth[-1],
        "kb_delta": m.kb_growth[-1] - m.kb_growth[0],
        "hit_rate_current": m.hit_rate[-1],
        "series": m.kb_growth,
        "hit_rate_series": m.hit_rate,
        "wow_change": slope_pct_change(m.hit_rate) * -1.0,  # hit-rate drop = degrade
    }


PANEL_BUILDERS: List[Callable[[Metrics], Dict]] = [
    panel_throughput,
    panel_latency,
    panel_cost,
    panel_storage,
]


def build_summary(m: Metrics) -> Dict:
    panels = [build(m) for build in PANEL_BUILDERS]
    return {
        "generated_at": int(time.time()),
        "window_hours": HOURS,
        "panels": panels,
        "alerts": evaluate_alerts(panels),
    }


# --------------------------------------------------------------------------
# Alerting
# --------------------------------------------------------------------------

def evaluate_alerts(panels: Sequence[Dict], threshold: float = ALERT_THRESHOLD) -> List[Dict]:
    """Fire when any trend degrades by more than `threshold` week-over-week."""
    alerts = []
    for p in panels:
        change = p.get("wow_change", 0.0)
        degraded = change < -threshold  # throughput/hit-rate down, or cost/latency up
        if p["id"] in ("cost", "latency"):
            degraded = change > threshold
        if degraded:
            alerts.append({
                "panel": p["id"],
                "title": p["title"],
                "wow_change": round(change, 4),
                "message": f"{p['title']} degraded {abs(change) * 100:.1f}% week-over-week",
            })
    return alerts


# --------------------------------------------------------------------------
# HTTP server: GET /metrics/summary
# --------------------------------------------------------------------------

def make_handler(metrics: Metrics) -> type:
    class SummaryHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?")[0] != "/metrics/summary":
                self.send_error(404, "Not Found")
                return
            body = json.dumps(build_summary(metrics), indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:  # quiet
            pass

    return SummaryHandler


# --------------------------------------------------------------------------
# Terminal rendering
# --------------------------------------------------------------------------

def render_dashboard(m: Metrics) -> str:
    s = build_summary(m)
    out = ["=" * 60, " STATUS DASHBOARD ".center(60, "="), "=" * 60]
    for p in s["panels"]:
        out.append(f"\n{p['title']}")
        out.append("  " + p.get("sparkline", ""))
        if "sparkline_p50" in p:
            out.append("  p50 " + p["sparkline_p50"])
            out.append("  p95 " + p["sparkline_p95"])
        if "sparkline_hit_rate" in