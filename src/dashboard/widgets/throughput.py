# src/dashboard/metrics.py
"""Aggregated telemetry metrics backing the System Health dashboard widget.

All aggregates are derived from the append-only task telemetry log at
``data/telemetry/tasks.jsonl`` (one JSON object per line).

Public entry point::

    from src.dashboard.metrics import get_metrics

    metrics = get_metrics(range="14d")

The returned mapping contains the four panels rendered by the widget:

``success_rate``
    Saturated success-rate gauge (``value`` in ``[0, 1]`` plus a ``0..5``
    saturation level and a rendered arc).
``throughput``
    Sparkline of tasks/hour over the trailing 14 days.
``complexity``
    Histogram of tasks bucketed by tool-call count and by duration.
``latency``
    p50/p95 duration per task type.
``knowledge_coverage``
    Percentage of *today's* tasks that retrieved at least one KB entry.

...plus the ``system dashboard`` widget trio added for the health board:

``task_volume``
    Hourly task-volume sparkline covering the trailing 7 days
    (``SPARKLINE_DAYS * HOURS_PER_DAY`` buckets, oldest first).
``cost_latency``
    p50/p95 duration *and* p50/p95 token cost, grouped by ``task_type``.
``knowledge_coverage_gauge``
    Gauge (``value`` in ``[0, 1]``) of today's tasks that matched an
    existing knowledge-base entry.

...and the ``TaskThroughputWidget`` quartet rendered by the operations
dashboard:

``throughput_sparkline``
    Hourly task-count sparkline for the trailing 24 hours with a p50/p95
    duration overlay per bucket.
``success_rate_trend``
    Daily success rate over the trailing 30 days; when the
    SilentFailureDetector is in the ``WARN`` state the trend carries a
    banner line.
``kb_coverage``
    Bar of tasks-with-matching-KB-entry over total tasks, plus the top
    ``UNCOVERED_TOP_N`` uncovered signatures.
``cost_trend``
    Cost-per-task and token-per-task trend over the trailing 30 days.

...and the ``ThroughputWidget`` trio rendered by the ops dashboard:

``throughput_hourly``
    Hourly task-count sparkline for the trailing 24 hours.
``success_rate_gauge``
    Saturated success-rate gauge over the trailing 24 hours.
``cost_per_task``
    Mean token cost per task, bucketed by ``task_type``.

...and the ``ThroughputTrendWidget`` row rendered by the ops dashboard:

``throughput_trend``
    30-day sparkline of tasks/day (``THROUGHPUT_TREND_DAYS`` buckets,
    oldest first) paired with a Wilson 95% confidence interval on the
    window's success rate, rendered as a caption of the form
    ``n=1188, 100.0% [99.68, 100.0]`` (sample size, point estimate and
    the lower/upper bounds as percentages).  The second row of the same
    widget plots the near-miss count per day, read from
    ``metrics/soft_failures.jsonl`` (one JSON object per line, keyed by
    ``ts`` and bucketed by local day so that both rows share a single
    x-axis).  The widget is registered with the existing widget registry
    under the key ``throughput_trend`` and therefore appears on
    ``/dashboard`` without any routing changes.
"""