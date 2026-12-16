"""Operations dashboard: throughput health widget + metrics summary endpoint.

Exposes:
  * ``ThroughputHealthWidget`` -- renders the four-panel throughput health card.
  * ``GET /metrics/summary``   -- the same payload the widget renders, as JSON,
                                 for scraping by external monitors.
"""

from __future__ import annotations

import html
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from flask import Blueprint, Response, current_app, jsonify

# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------

SPARKLINE_HOURS = 24
SUCCESS_TREND_DAYS = 7
KB_GROWTH_DAYS = 30

P95_VS_MEDIAN_MULTIPLIER = 2.0   # red flag when p95 > 2x the 7-day median p95
KB_HIT_RATE_FLOOR = 40.0         # red flag when KB hit-rate < 40%

HISTOGRAM_BUCKETS_MS = (0, 25, 50, 100, 200, 400, 800, 1600, 3200, 6400)

metrics_bp = Blueprint("metrics", __name__, url_prefix="/metrics")


# --------------------------------------------------------------------------
# Data access (override in tests / swap for the real metrics store)
# --------------------------------------------------------------------------

def _store() -> Any:
    return current_app.extensions["ops_metrics"]


def fetch_tasks_per_hour(hours: int = SPARKLINE_HOURS) -> List[Dict[str, Any]]:
    """Return ``[{ts, count}, ...]`` oldest-first for the trailing *hours*."""
    return _store().tasks_per_hour(hours=hours)


def fetch_latency_percentiles() -> Dict[str, float]:
    """Return ``{p50, p95, p99}`` in milliseconds for the current window."""
    return _store().latency_percentiles()


def fetch_latency_histogram() -> List[Dict[str, Any]]:
    """Return ``[{bucket_ms, count}, ...]`` for the current window."""
    return _store().latency_histogram(edges=HISTOGRAM_BUCKETS_MS)


def fetch_success_rate(days: int = SUCCESS_TREND_DAYS) -> List[Dict[str, Any]]:
    """Return ``[{date, rate}, ...]`` oldest-first, *rate* in percent."""
    return _store().success_rate(days=days)


def fetch_p95_history(days: int = SUCCESS_TREND_DAYS) -> List[float]:
    """Return per-day p95 latency (ms), oldest-first, for the median baseline."""
    return _store().p95_history(days=days)


def fetch_kb_growth(days: int = KB_GROWTH_DAYS) -> List[Dict[str, Any]]:
    """Return ``[{date, docs, hit_rate}, ...]`` oldest-first."""
    return _store().kb_growth(days=days)


# --------------------------------------------------------------------------
# Payload construction
# --------------------------------------------------------------------------

def build_summary() -> Dict[str, Any]:
    """Build the single payload shared by the widget and the JSON endpoint."""
    spark = fetch_tasks_per_hour(SPARKLINE_HOURS)
    percentiles = fetch_latency_percentiles()
    histogram = fetch_latency_histogram()
    success = fetch_success_rate(SUCCESS_TREND_DAYS)
    kb = fetch_kb_growth(KB_GROWTH_DAYS)

    p95_history = fetch_p95_history(SUCCESS_TREND_DAYS)
    median_p95 = statistics.median(p95_history) if p95_history else 0.0
    p95 = float(percentiles.get("p95", 0.0))

    latest_kb = kb[-1] if kb else {"docs": 0, "hit_rate": 0.0}
    hit_rate = float(latest_kb.get("hit_rate", 0.0))

    flags: List[Dict[str, str]] = []
    if median_p95 > 0 and p95 > P95_VS_MEDIAN_MULTIPLIER * median_p95:
        flags.append(
            {
                "code": "P95_LATENCY_SPIKE",
                "severity": "red",
                "message": (
                    f"p95 latency {p95:.0f}ms exceeds "
                    f"{P95_VS_MEDIAN_MULTIPLIER:g}x the {SUCCESS_TREND_DAYS}-day "
                    f"median ({median_p95:.0f}ms)"
                ),
            }
        )
    if hit_rate < KB_HIT_RATE_FLOOR:
        flags.append(
            {
                "code": "KB_HIT_RATE_LOW",
                "severity": "red",
                "message": (
                    f"Knowledge-base retrieval hit-rate {hit_rate:.1f}% is below "
                    f"the {KB_HIT_RATE_FLOOR:.0f}% floor"
                ),
            }
        )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tasks_per_hour_24h": spark,
        "latency": {
            "p50_ms": float(percentiles.get("p50", 0.0)),
            "p95_ms": p95,
            "p99_ms": float(percentiles.get("p99", 0.0)),
            "histogram": histogram,
            "median_p95_7d_ms": median_p95,
        },
        "success_rate_7d": success,
        "knowledge_base": {
            "growth": kb,
            "docs": int(latest_kb.get("docs", 0)),
            "hit_rate_pct": hit_rate,
        },
        "flags": flags,
        "healthy": not flags,
    }


# --------------------------------------------------------------------------
# Widget
# --------------------------------------------------------------------------

@dataclass
class ThroughputHealthWidget:
    """Four-panel throughput health card for the operations dashboard.

    Panels:
      1. tasks/hour sparkline (last 24h)
      2. latency p50/p95/p99 histogram
      3. success-rate trend (7 days)
      4. knowledge-base growth curve with retrieval hit-rate
    """

    title: str = "Throughput Health"
    sparkline_width: int = 480
    sparkline_height: int = 64
    show_flags: bool = True
    payload: Optional[Dict[str, Any]] = field(default=None, repr=False)

    # -- helpers ---------------------------------------------------------

    def _svg_sparkline(self, values: Sequence[float]) -> str:
        if not values:
            return '<svg class="sparkline empty" role="img" aria-label="no data"></svg>'
        w, h = self.sparkline_width, self.sparkline_height
        lo, hi = min(values), max(values)
        span = (hi - lo) or 1.0
        step = w / max(len(values) - 1, 1)
        pts = " ".join(
            f"{i * step:.1f},{h - ((v - lo) / span) * (h - 4) - 2:.1f}"
            for i, v in enumerate(values)
        )
        return (
            f'<svg class="sparkline" viewBox="0 0 {w} {h}" '
            f'width="{w}" height="{h}" role="img" '
            f'aria-label="tasks per hour, last {len(values)} hours">'
            f'<polyline fill="none" stroke="currentColor" stroke-width="2" '
            f'points="{pts}"/></svg>'
        )

    def _histogram_bars(self, histogram: Sequence[Dict[str, Any]]) -> str:
