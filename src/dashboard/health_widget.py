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
  * CLI  -- ``system health dashboard``, the four-panel health dashboard
    described below, with ``--json`` and ``--coverage-floor`` for CI.
  * CLI  -- ``system dashboard``, the terminal health widget described below,
    with ``--json`` for piping into monitoring.
  * CLI  -- ``agent dashboard``, the agent-facing health widget described
    below, rendered to the terminal or to HTML with ``--html``.
  * CLI  -- ``dashboard``, the compact terminal widget described below, with
    per-panel thresholds and exit code 1 on breach.
  * CLI  -- ``dashboard --panel health``, the ops-dashboard health panel
    described below, also embedded in the daily digest email.
  * CLI  -- ``dashboard``, the terminal health widget described below, with
    ``--json`` for cron capture and ``--diff`` against the prior day's
    snapshot.
  * CLI  -- ``system-health``, the top-level sparkline widget described below.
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

System dashboard
----------------

``system dashboard`` renders a terminal widget of four panels, built on the
same integrity signals:

  1. Success rate -- the current rate with a 7-day sparkline of daily rates
     beneath it, annotated with the 7-day mean so a saturated or decaying run
     is visible without reading the raw number.
  2. p95 latency trend -- one p95 series per top-5 task_type by volume across
     the trailing 7 days, with the current value labelled per series.
  3. Knowledge base growth -- entries added per day, the running total, and
     the top 5 most-retrieved patterns ranked by retrieval count.
  4. Canary status -- last run time plus the pass/fail count for the trailing
     window, rendered red when the last run is older than the configured
     staleness limit.

``--json`` emits the same payload as a single object (``success_rate``,
``latency_p95``, ``kb_growth``, ``canary``) for piping into monitoring.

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

Each panel has its own threshold (``--volume-floor``, ``--p

``dashboard`` (terminal widget)
-------------------------------

``dashboard`` also renders a standalone terminal widget of four panels,
derived entirely from the existing on-disk artefacts: it reads ``traces/``
and ``kb/`` only and writes no new storage, so it is safe to run from cron
without disturbing the metrics pipeline.

  1. Throughput sparkline -- tasks per day over the trailing 14 days, drawn
     with eight-level braille blocks and annotated with the 14-day total and
     the mean daily rate, so a quiet fortnight is visible at a glance.
  2. Success vs. silent degradation -- the headline success rate beside two
     degradation indicators computed from the same traces: the retry rate
     (tasks that were re-run after a failed attempt) and p95 drift, the
     change in p95 duration between the first and second half of the window.
     A run can hold a 100% success rate while both indicators climb; the
     panel flags that combination as *silent degradation* rather than
     reporting green.
  3. KB growth curve -- entries added per day across the window with the
     running total, plus the current candidate count (entries awaiting
     promotion from ``kb/``), so a growing-but-unpromoted KB is distinguishable
     from a flat one.
  4. Top task types -- the top 5 task types by volume and, separately, the top
     5 by latency cost (tasks x p95 duration), each with its share of the
     window, so expensive-but-rare work is not hidden behind busy-but-cheap
     work.

``--json`` emits the same payload as a single object (``throughput``,
``degradation``, ``kb_growth``, ``top_task_types``) for piping into
monitoring.

System health dashboard
-----------------------

``system health dashboard`` renders the health dashboard as four panels,
followed by a single signal-coverage line:

  1. Throughput sparkline -- tasks per hour over the trailing 24 hours, drawn
     with eight-level braille blocks and annotated with the 2