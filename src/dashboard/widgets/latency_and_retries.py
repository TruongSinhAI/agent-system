```python
"""Dashboard widget: 'Operational Health'.

Renders three panels on the operations dashboard:

  1. Task duration trend (p50 / p95 / p99) over the trailing 7 days.
  2. Retry-and-recover count per hour (tasks that only succeeded after a retry).
  3. Top-5 slowest task signatures.

Backed by ``GET /metrics/health``, which aggregates the duration histograms and
retry counters that the executor already emits into the metrics registry.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from dashboard import register_widget
from metrics import REGISTRY  # executor-emitted histograms / counters

HISTOGRAM_NAME = "executor_task_duration_seconds"
RETRY_COUNTER_NAME = "executor_task_retries_total"
RECOVERED_COUNTER_NAME = "executor_task_recovered_total"
SIGNATURE_LABEL = "task_signature"
OUTCOME_LABEL = "outcome"

WINDOW_DAYS = 7
BUCKET_SECONDS = 3600  # one hour per bucket
TOP_N = 5


# --------------------------------------------------------------------------
# Aggregation helpers
# --------------------------------------------------------------------------
@dataclass
class DurationSummary:
    p50: float
    p95: float
    p99: float
    count: int


def _percentile_from_histogram(
    buckets: Sequence[tuple[float, int]], total: int, q: float
) -> float:
    """Linear interpolation of a quantile over cumulative histogram buckets."""
    if total <= 0:
        return 0.0
    target = q * total
    cumulative = 0
    for upper_bound, count in sorted(buckets, key=lambda b: b[0]):
        if cumulative + count >= target:
            return float(upper_bound)
        cumulative += count
    return float(buckets[-1][0]) if buckets else 0.0


def _summarize(buckets: Sequence[tuple[float, int]], total: int) -> DurationSummary:
    return DurationSummary(
        p50=_percentile_from_histogram(buckets, total, 0.50),
        p95=_percentile_from_histogram(buckets, total, 0.95),
        p99=_percentile_from_histogram(buckets, total, 0.99),
        count=total,
    )


def _hour_buckets(now: datetime) -> List[int]:
    """Epoch-hour boundaries covering the trailing 7 days, oldest first."""
    start = (now - timedelta(days=WINDOW_DAYS)).replace(
        minute=0, second=0, microsecond=0
    )
    hours = int(WINDOW_DAYS * 24)
    return [int((start + timedelta(hours=i)).timestamp()) for i in range(hours)]


# --------------------------------------------------------------------------
# Endpoint backing store
# --------------------------------------------------------------------------
def collect_health_metrics(
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Aggregate executor histograms and retry counters into panel payloads."""
    now = now or datetime.now(timezone.utc)
    hour_starts = _hour_buckets(now)

    duration_series: List[Dict[str, Any]] = []
    retry_series: List[Dict[str, int]] = []
    signature_totals: Dict[str, List[float]] = {}

    for hour in hour_starts:
        hour_end = hour + BUCKET_SECONDS

        # (1) duration percentiles per hour
        hist = REGISTRY.histogram(
            HISTOGRAM_NAME, start=hour, end=hour_end
        )
        total = sum(count for _, count in hist)
        summary = _summarize(hist, total)
        duration_series.append(
            {
                "ts": hour,
                "p50": summary.p50,
                "p95": summary.p95,
                "p99": summary.p99,
                "count": total,
            }
        )

        # (2) retry-and-recover: successes that followed at least one retry
        recovered = REGISTRY.counter(
            RETRY_COUNTER_NAME,
            start=hour,
            end=hour_end,
            labels={OUTCOME_LABEL: "success", "retried": "true"},
        )
        retry_series.append({"ts": hour, "count": int(recovered)})

        # (3) per-signature duration mass for the slowest-signature panel
        for sample in REGISTRY.histogram_by_label(
            HISTOGRAM_NAME, start=hour, end=hour_end, label=SIGNATURE_LABEL
        ):
            sig = sample.labels.get(SIGNATURE_LABEL, "<unknown>")
            mean = sample.mean or 0.0
            signature_totals.setdefault(sig, []).append(mean * sample.count)

    slowest = sorted(
        (
            {"signature": sig, "mean_seconds": round(sum(v) / max(1, 1), 4)}
            for sig, v in signature_totals.items()
        ),
        key=lambda row: row["mean_seconds"],
        reverse=True,
    )[:TOP_N]

    return {
        "window_days": WINDOW_DAYS,
        "generated_at": int(now.timestamp()),
        "duration_trend": duration_series,
        "retry_recover_per_hour": retry_series,
        "slowest_signatures": slowest,
    }


# --------------------------------------------------------------------------
# HTTP endpoint
# --------------------------------------------------------------------------
def register_routes(app) -> None:
    @app.route("/metrics/health", methods=["GET"])
    def metrics_health():
        payload = collect_health_metrics()
        return payload, 200, {"Content-Type": "application/json"}


# --------------------------------------------------------------------------
# Dashboard widget
# --------------------------------------------------------------------------
@register_widget("operational_health", title="Operational Health", width=12)
def operational_health_widget(ctx) -> str:
    data = ctx.fetch("/metrics/health")

    trend = data["duration_trend"]
    retries = data["retry_recover_per_hour"]
    slowest = data["slowest_signatures"]

    lines = [
        '<section class="widget widget--operational-health">',
        "  <h2>Operational Health</h2>",
        '  <div class="widget__grid widget__grid--3">',
        _render_duration_panel(trend),
        _render_retry_panel(retries),
        _render_slowest_panel(slowest),
        "  </div>",
        "</section>",
    ]
    return "\n".join(lines)


def _render_duration_panel(trend: List[Dict[str, Any]]) -> str:
    return "\n".join(
        [
            '    <div class="panel panel--duration-trend">',
            "      <h3>Task duration (p50 / p95 / p99, 7d)</h3>",
            '      <canvas data-chart="line"'
            ' data-series="p50,p95,p99"'
            f' data-points="{len(trend)}"></canvas>',
            "      <script type='application/json'>%s</script>" % _json(trend),
            "    </div>",
        ]
    )


def _render_retry_panel(retries: List[Dict[str, int]]) -> str:
    total = sum(row["count"] for row in retries)
    return "\n".join(
        [
            '    <div class="panel panel--retry-recover">',
            "      <h3>Retry-and-recover per hour</h3>",
            f'      <p class="panel__total">{total} recovered in window</p>',
            '      <canvas data-chart="bar"'
            f' data-points="{len(retries)}"></canvas>',
            "      <script type='application/json'>%s</script>" % _json(retries),
            "    </div>",
        ]
    )


def _render_slowest_panel(slowest: List[Dict[str, Any]]) -> str:
    rows = "\n".join(
        "        <tr><td>{sig}</td><td>{ms}</td></tr>".format(
            sig=row["signature"], ms=f"{row['mean_seconds'] * 1000:.1f} ms"
        )
        for row in slowest
    )
    return "\n".join(
        [
            '    <div class="panel panel--slowest">',
            f"      <h3>Top {TOP