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

...and the ``ThroughputDigestWidget`` row added for the weekly review:

``throughput``
    Daily task-volume sparkline over ``THROUGHPUT_DIGEST_DAYS`` days
    (oldest first), drawn beneath a success-rate line compared against
    the pinned baseline recorded in ``config/baseline.json`` (the delta
    is rendered as ``+2.1pt`` / ``-0.4pt`` against that baseline rather
    than against the previous window).  The remaining rows of the same
    widget plot the mean attempts-per-task trend, the p95 latency trend
    and the knowledge-base growth curve (entries added per week, read
    from ``knowledge/entries.jsonl`` and bucketed by ISO week).  The
    widget closes with a ``top 5 repeated patterns`` table sourced from
    ``knowledge/success_patterns.jsonl`` (one JSON object per line,
    ranked by occurrence count and truncated to ``PATTERN_TOP_N``).

...and the ``SystemPulseWidget`` quartet added for the health tab:

``pulse_volume``
    14-day sparkline of task volume (``PULSE_DAYS`` daily buckets,
    oldest first), sharing its x-axis with the three panels below.
``pulse_latency``
    p50/p95/p99 duration percentiles per ``task_type``, sorted by p99
    descending; the p99 column is what the alert rule below reads.
``pulse_burn``
    Token and cost burn per day (two stacked series, oldest first)
    overlaid with a 7-day rolling average of the combined burn
    (``PULSE_ROLLING_WINDOW`` days, centred on the trailing window).
``pulse_verdicts``
    Donut of the verdict mix over the same 14-day window, one slice per
    ``SUCCESS`` / ``DEGRADED`` / ``PARTIAL`` / ``FAILED`` verdict, with
    the raw counts and share of total rendered in the legend.

The pulse panels are exported together: passing ``--export csv`` writes
the four series as a single CSV (one row per day, columns
``day,volume,p50,p95,p99,roll_mean_tokens,roll_mean_cost,verdict_counts``)
to ``reports/pulse/`` and is the only export format supported; any other
value raises ``ValueError``.  A red banner is rendered above the quartet
whenever the window's p95 latency exceeds the 7-day rolling mean by more
than ``PULSE_P95_ALERT_PCT`` (25%), naming the offending ``task_type``.
The widget is registered in ``src/dashboard/layout.py`` under the new
``health`` tab.

Weekly digest generator
-----------------------

``report weekly --format md`` renders the same five series as a Markdown
digest and is emitted every Monday (``DIGEST_WEEKDAY``), appending the
result to ``reports/weekly/`` as ``YYYY-Www.md``.  The generator reuses
the ``throughput`` widget's aggregators so the digest and the dashboard
never disagree; ``--format md`` is the only supported format and any
other value raises ``ValueError``.

ThroughputWidget
----------------

``ThroughputWidget`` renders three panels over the trailing
``THROUGHPUT_DAILY_DAYS`` (30) days:

``throughput_daily_bars``
    Daily task count as a 30-day bar chart (one bar per local day,
    oldest first) with a success-rate overlay line drawn on the same
    x-axis; the line is scaled to the right-hand axis so that both
    series share a single set of day ticks.
``quality_by_task_type``
    Breakdown table of task count and mean quality score per
    ``task_type``, sorted by task count descending; the mean quality
    score is the mean of the per-task ``quality`` field, omitted for
    task types that carry no quality readings.
``kb_growth``
    Knowledge-base growth sparkline (entries added per day over the
    same 30-day window, read from ``knowledge/entries.jsonl``) with the
    current total entry count rendered alongside it.

The widget renders as HTML and is mounted on the existing dashboard; no
routing changes are required.  For programmatic use the same three
panels are available via ``--widget throughput --format json``, which
emits a single JSON object keyed by the panel names above; ``json`` is
the only supported format for that flag and any other value raises
``ValueError``.

ThroughputAndCostWidget
-----------------------

``ThroughputAndCostWidget`` renders three panels from the same
``data/telemetry/`` log:

``throughput_hourly_with_mean``
    Tasks-per-hour sparkline for the trailing 24 hours (24 hourly
    buckets, oldest first) with a 7-day mean overlay drawn as a dashed
    line on the same x-axis, so a spike can be read against the
    trailing baseline.
``latency_and_cost``
    Median and p95 task duration alongside the mean token cost per
    task, each annotated with a week-over-week delta arrow
    (``up`` / ``down`` /