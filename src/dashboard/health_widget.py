"""System health: surface metric-integrity warnings instead of raw success rates.

Raw success rates are trivially gameable: a run that never exercises a
verification gate, or one that only ever replays trivial tasks, reports 100%
while proving very little.  This module computes *integrity* signals and
exposes them through three surfaces:

  * CLI  -- ``system health`` (subcommand of the ``system`` CLI group), with
    ``check`` and ``widget`` actions plus a ``--json`` payload.
  * CLI  -- ``system dashboard show``, the four-panel operator dashboard
    (trust / trend / learning / friction), with ``--json`` and
    ``--alert-threshold`` for CI and cron.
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