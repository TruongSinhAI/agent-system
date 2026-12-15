"""Quality trend widget + regression detection for the task dashboard.

This module provides:

* :class:`QualityTrendWidget` -- a 7-day rolling, per-task-domain view of
  success rate, p95 latency, tokens/task, retry rate and verification pass
  rate, rendered as unicode sparklines.
* :class:`RegressionDetector` -- raises a :class:`DashboardAlert` when any
  tracked metric worsens by more than 20% week-over-week, or when a single
  domain's success rate falls below the 95% floor (even if the global rate is
  100%).
* :class:`QualityTrendDashboardWidget` -- the ``quality-trend`` widget. It
  renders three panels over a rolling 30-day window:

  1. a stacked area chart of :class:`OutcomeGrade` distribution (full grade
     histogram, not merely success/fail),
  2. p50/p95 latency and token cost broken down per task type,
  3. the knowledge base growth curve with a retrieval-hit-rate overlay.

  The same widget can be exported as JSON for external alerting via
  :meth:`QualityTrendDashboardWidget.to_dict` /
  :meth:`QualityTrendDashboardWidget.export_json` (default target
  ``dashboard/data/quality_trend.json``).
* :class:`QualityTrendPanel` -- the ``quality-trend-panel`` widget. It renders
  four time-series over a selectable window (:class:`PanelWindow`: ``24h``,
  ``7d`` or ``30d``):

  1. ``degraded_rate`` -- share of tasks graded :data:`OutcomeGrade.DEGRADED`
     (or worse) per bucket,
  2. ``unverified_rate`` -- share of tasks that completed without a passing
     verification step per bucket,
  3. p50/p95 wall-clock latency per ``task_type`` per bucket,
  4. knowledge entries added vs. retrieved -- the "learning ratio"
     (``added / retrieved``) per bucket.

  A red banner is emitted when ``unverified_rate`` exceeds 20% over the
  selected window, or when the learning ratio is ``< 0.1``.
* :class:`SignalQualityWidget` -- the ``signal-quality`` widget. It replaces
  the single success-rate number with four panels over a rolling 30-day
  window:

  1. a success-rate sparkline over 30 days (daily buckets, with the 7-day
     mean overlaid),
  2. a latency p50/p95/p99 histogram per ``task_type``,
  3. a token-cost-per-task trend with a 7-day moving average, and
  4. a ``near-miss`` counter listing tasks that succeeded but tripped a soft
     threshold -- ``retries > 0``, ``duration_ms > 3x`` the p95 for their
     task type, output truncated, or self-reported confidence ``< 0.7``.

  It is backed by :meth:`SignalQualityWidget.fetch`, which calls
  ``GET /api/metrics/quality?window=30d``; that endpoint reads from the new
  ``task_metrics`` table (columns ``task_id``, ``ts``, ``task_type``,
  ``duration_ms``, ``tokens_in``, ``tokens_out``, ``retries``, ``success``,
  ``near_miss_flags``).
* :class:`QualityTrendDetail