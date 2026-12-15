Scheduled reflection agent.

Invoked by cron as::

    python -m src.agents.reflection_agent --window 7d

What it does
------------
1. Samples the task log for everything recorded in the last ``--window``
   (default ``7d``) and clusters the tasks by ``normalized_intent``.
2. Flags anomalies per cluster:
   * high retry counts,
   * degraded outcomes (repeated failures, low ``quality_score``),
   * unusual latency (p95 far above the cluster median),
   * high token cost despite ``success``.
3. For every flagged cluster it generates a *candidate knowledge entry* and,
   where the failure is systematic, a *rule update* (retry policy, timeout,
   prompt or tool-selection change).
4. Candidates and rule updates are appended to the review queue at
   ``data/knowledge/pending.md``; a weekly digest naming the top 3 friction
   points is written to ``reports/reflection-<YYYY-MM-DD>.md``.

Runs on cron or as a pre-flight step in the daily report::

    agent reflect --window 7d   # pre-flight before the daily report

Promotion / rejection of candidates is handled by the knowledge-base CLI::

    python -m src.cli.kb promote <entry_id>   # status -> 'active'
    python -m src.cli.kb reject  <entry_id>   # status -> 'rejected'

The status-transition helpers used by that CLI live in this module
(:func:`promote_entry`, :func:`reject_entry`) so the review workflow and the
agent share one implementation.

Weekly reflection
-----------------
The same clustering pass powers the weekly reflection run, normally invoked
through the agent entry point::

    agent reflect --window 7d

A reflection run

* clusters the window's tasks by ``normalized_intent``,
* keeps the :data:`TOP_INTENTS` highest-frequency intents,
* for each of those intents
  1. synthesises the best-performing plan from the successful runs
     (:func:`synthesize_plan`),
  2. drafts a candidate knowledge-base procedure entry and any accompanying
     rule update (:func:`draft_candidate`),
  3. flags the intent as ``needs optimization`` when retries, latency or token
     cost are out of line with the cluster baseline (:func:`needs_optimization`),
* appends every candidate to the review queue
  ``data/knowledge/pending.md`` (:func:`enqueue_pending`),
* writes the weekly digest with the top 3 friction points to
  ``reports/reflection-YYYY-MM-DD.md`` (:func:`write_report`).