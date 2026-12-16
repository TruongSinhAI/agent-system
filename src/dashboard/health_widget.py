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
  * CLI  -- ``system dashboard``, the four-panel telemetry widget described
    below, reading ``telemetry/near_misses.jsonl`` and ``knowledge/base.jsonl``
    with ``--json`` and ``--watch 5s``.
  * CLI  -- ``agent dashboard``, the agent-facing health widget described
    below, rendered to the terminal or to HTML with ``--html``.
  * CLI  -- ``dashboard``, the compact terminal widget described below, with
    per-panel thresholds and exit code 1 on breach.
  * CLI  -- ``dashboard --panel health``, the ops-dashboard health panel
    described below, also embedded in the daily digest email.
  * CLI  -- ``dashboard``, the terminal health widget described below, with
    ``--json`` for cron capture and ``--diff`` against the prior day's
    snapshot.
  * CLI  -- ``dashboard``, the single-screen health panel described below,
    with exit code 1 when KB growth stalls for three consecutive days.
  * CLI  -- ``dashboard``, the terminal + HTML health widget described below,
    with ``--html`` for browser capture and ``--json`` for monitoring.
  * CLI  -- ``system-health``, the top-level sparkline widget described below.
  * CLI  -- ``system --dashboard``, the health dashboard widget described
    below, with ``--json`` for monitoring capture.
  * CLI  -- ``dashboard``, the four-panel health view described below, with
    ``--format json`` for external monitoring.
  * CLI  -- ``dashboard``, the single terminal/HTML panel described below,
    with four widgets, ``--refresh 60s`` auto-refresh and a weekly markdown
    digest written to ``reports/weekly.md``.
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

Dashboard (terminal + HTML health widget)
-----------------------------------------

``dashboard`` renders a health widget to the terminal, or to a standalone
HTML page with ``--html``, built on the same integrity signals:

  1. Throughput sparkline -- tasks per day over the trailing 14 days, drawn
     with braille blocks and annotated with the 14-day total and the peak day,
     so a flat or collapsing run is visible at a glance.
  2. Quality-score histogram -- the distribution of per-task quality scores
     read from ``telemetry/quality.jsonl``, bucketed into ten bins, so a run
     that is uniformly "fine" but never excellent is distinguishable from a
     bimodal one.
  3. Knowledge base growth curve -- cumulative KB entries over the same 14-day
     window, with the top 5 task_types ranked by ``kb_hit`` rate beneath it, so
     a growing-but-unused KB is distinguishable from a flat one.
  4. Stale signals banner -- fires when ``failures == 0`` *and* ``kb entries
     == 0`` *and* quality-score variance is low for 7 consecutive days, and
     warns that observability has gone flat: the run is neither failing nor
     learning, so the success rate no longer carries information.

``--json`` emits the same payload as a single object (``throughput``,
``quality_histogram``, ``kb_growth``, ``stale_signals``) for piping into
monitoring.

System dashboard (telemetry widget)
-----------------------------------

``system dashboard``

Dashboard (health widget with coverage gaps)
--------------------------------------------

DashboardWidget 'Signal Coverage'
---------------------------------

:class:`DashboardWidget` named ``Signal Coverage`` reports, per monitored
metric, whether the metric is still *reading* at all.  It tracks six metrics:

  * ``success_rate``
  * ``failure_count``
  * ``latency``
  * ``cost``
  * ``kb_hit_rate``
  * ``kb_growth``

For each metric the widget reports three things:

  1. Current value   -- the latest reading, rendered ``n/a`` when the metric
     has never been sampled.
  2. Non-trivial history -- whether the metric has *ever* produced a
     non-trivial reading (a value that is not zero, not empty, and not the
     default placeholder), rendered as ``yes`` / ``never``.
  3. Blind spot flag -- set when the metric has been constant or empty for
     more than 7 consecutive days, i.e. the series has stopped carrying
     information even though it still reports a number.

Rendering is a table with one row per metric and the columns ``METRIC``,
``CURRENT``, ``SEEN``, ``BLIND SPOT``, ``ACTION``.  Blind spots carry a red
badge (``[BLIND]`` in colour terminals, ``!!`` in plain text), and every row
carries a recommended action string, for example:

  success_rate   -> "inject a canary task that is expected to fail"
  failure_count  -> "replay the last regression suite to prove the counter"
  latency        -> "sample p95 on a synthetic 30s task"
  cost           -> "run one billed task to re-establish token accounting"
  kb_hit_rate    -> "query a known pattern to confirm retrieval is wired"
  kb_growth      -> "seed one knowledge entry from today's near miss"

The widget exits 1 when

Dashboard (single terminal/HTML panel, four widgets)
------------------------------------------------