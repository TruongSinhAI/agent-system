System health: surface metric-integrity warnings instead of raw success rates.

Raw success rates are trivially gameable: a run that never exercises a
verification gate, or one that only ever replays trivial tasks, reports 100%
while proving very little.  This module computes *integrity* signals and
exposes them through five surfaces:

  * CLI  -- ``system health`` (subcommand of the ``system`` CLI group), with
    ``check`` and ``widget`` actions plus a ``--json`` payload.
  * CLI  -- ``system dashboard show``, the four-panel operator dashboard
    (trust / trend / learning / friction), with ``--json`` and
    ``--alert-threshold`` for CI and cron.
  * CLI  -- ``agent dashboard``, the agent-facing health widget described
    below, rendered to the terminal or to HTML with ``--html``.
  * CLI  -- ``dashboard``, the compact terminal widget described below, with
    per-panel thresholds and exit code 1 on breach.
  * CLI  -- ``dashboard --panel health``, the ops-dashboard health panel
    described below, also embedded in the daily digest email.
  * UI   -- :func:`render_health_widget`, the dashboard panel body.

Integrity signals implemented:

  SATURATED_METRIC  alert   success_rate == 100% for > 50 consecutive tasks
  EMPTY_KB          alert   knowledge_entries == 0 and tasks > 20
  UNVERIFIED_RATIO  gauge   share of tasks lacking any verification gate
  COVERAGE          stat    % of distinct task_types exercised in the last 7 days

Operator dashboard
------------------

:func:`render_health_widget` is backed by :class:`HealthWidget`, which renders
four panels *beyond* the raw success rate:

  1. Throughput trend  -- a 14-day sparkline with a 7-day moving average
     overlaid, so a flat or decaying run is visible at a glance.
  2. Latency profile   -- p50/p95/p99 histogram per task type.
  3. Token spend       -- tokens burned per *successful* task, with the
     week-over-week delta that exposes efficiency regressions.
  4. Confidence banner -- degrades green -> amber -> red as
     ``task_volume x quality_score`` falls, and explicitly warns when high
     volume rests on unmeasured quality or an empty knowledge base.

The same payload is available to scripts via ``metrics health --json``.

:class:`SystemHealthDashboard` renders the wider operator view used by
``system dashboard show``:

  1. Trust Panel    -- success rate vs. verified

Ops dashboard health panel
--------------------------

:func:`render_health_widget` is backed by :class:`HealthWidget`, which renders
the ops dashboard's health view as four panels:

  1. Success-rate sparkline -- daily success rate over the last 30 days,
     drawn with eight-level braille blocks and annotated with the 7-day mean
     so a decaying run is visible without reading numbers.
  2. p95 duration trend by task type -- one p95 series per task type across
     the same 30-day window, with the current value labelled per series.
  3. KB growth curve -- entries added per week alongside the total entry
     count and the daily KB hit rate, so a flat KB is distinguishable from a
     KB that is growing but unused.
  4. No-data warnings banner -- fires when any metric has had zero samples in
     the last 24h, listing the affected metrics by name rather than rendering
     an empty panel that reads as "healthy".

The panel is registered as ``dashboard --panel health`` and is included in the
existing daily digest email, where the banner is rendered as a leading
warning block above the digest body.

Dashboard widget
----------------

``dashboard`` renders a compact terminal widget intended for CI and cron.
It is built on :class:`DashboardWidget` and shares the integrity signals
above.  Panels:

  1. Task volume sparkline -- tasks per day over the last 7 days, drawn with
     eight-level braille blocks and annotated with the day-over-day delta.
  2. Latency and cost trend -- p95 latency and cost-per-task overlaid across
     the same 7-day window, with the current values labelled.
  3. Knowledge base growth -- entries added per week, the KB hit rate, and
     the top 5 most-reused recipes ranked by hit count.
  4. Unlearned patterns -- high-frequency task signatures that still have no
     KB entry, ranked by occurrence count with the number of tasks affected.

Each panel has its own threshold (``--volume-floor``, ``--p95-limit``,
``--cost-limit``, ``--hit-rate-floor``, ``--unlearned-limit``); the command
exits 1 if any panel breaches its configured threshold, so it can be used
directly in CI or cron.

Health panel
------------

:class:`HealthPanel` is a five-tile dashboard widget, selectable with
``status --panel health`` (and reachable as ``dashboard --panel health``),
built on the same integrity signals.  Tiles:

  1. Task volume sparkline -- tasks per day over the last 7 days, drawn with
     eight-level braille blocks and annotated with the 7-day total.
  2. Success rate -- the current rate against the 7-day mean, so a saturated
     or decaying run is visible without reading the raw number.
  3. p50 / p95 latency -- both percentiles side by side for the last 7 days,
     with the current values labelled per series.
  4. Near-miss count -- tasks that failed a verification gate but were
     retried and passed, listed as a daily count with the 7-day total.
  5. Knowledge base growth -- entries added per week plus the top 5
     most-hit entries ranked by hit count.

The panel also reports a *learning velocity* metric, defined as
``new_kb_entries / total_tasks`` over the trailing 7 days.  It enters the
warning state when learning velocity stays below 0.01 for 7 consecutive
days, in which case the tile is rendered with an amber border and the
warning is included in the ``--json`` payload so CI and cron can assert on
it.

System health widget
--------------------

:class:`SystemHealthWidget` renders the ``system_health`` dashboard widget as
four panels, built on the same integrity signals:

  1. Task volume sparkline -- tasks per day over the last 30 days, drawn with
     eight-level braille blocks and annotated with the 7-day mean.
  2. Latency p50 / p90 trend -- both percentiles as a single overlaid trend
     line across the same 30-day window, with the current values labelled.
  3. KB entry growth curve -- net entries added per week over the trailing
     12 weeks, with the running total labelled at the final point.
  4. Silent-failure review queue -- the count of tasks that reported success
     without ever exercising a verification gate, listed as a single figure
     with the number of days it has been non-zero.

The widget is served by a new CLI command, ``dashboard --port 8765``, which
starts a local HTTP server on the given port and exposes the widget as a
single self-contained HTML page (no external assets, no JS framework).  The
server is single-process and intended for local operator use; the page
refreshes on reload rather than polling.

A warning banner is rendered above the four panels whenever any metric moves
by more than 20% week-over-week.  The banner lists each offending metric by
name with its signed delta, and the same list is included in the widget's
``--json`` payload under ``week_over_week_warnings`` so CI and cron can
assert on it.

Agent dashboard
---------------

``agent dashboard`` renders the agent-facing health widget, either as ANSI
terminal output or, with ``--html``, as a standalone HTML document.  It is
built on :class:`AgentDashboard` and shares the integrity signals above.

Panels:

  1. Throughput sparkline -- tasks/day over the last 30 days, drawn with
     eight-level braille blocks and annotated with the 7-day mean.
  2. Latency trend        -- p50 / p95 / p99 per day over the same 30-day
     window, as three overlaid series with the current values labelled.
  3. Top-5 task types by token cost -- ranked bar list showing tokens,
     share of total spend, and the week-over-week delta per type.
  4. Knowledge base growth curve -- entries added vs. consolidated per week
     for the last 12 weeks, drawn as paired bars so that consolidation
     outpacing addition is immediately visible.

