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

Nightly reflection
------------------
A second, lighter pass runs every night on a separate cron schedule::

    # nightly, at 02:30
    30 2 * * *  python -m src.agents.reflection_agent --daily   # reflection_agent.run_daily()

:func:`run_daily` covers the previous calendar day instead of a rolling window
and is aimed at fast-moving friction rather than long-horizon trends.

A nightly run

1. samples the day's *completed* tasks (``status`` in ``success`` /
   ``partial_success``; runs still in flight or cancelled are ignored),
2. clusters them by ``task_signature`` using the knowledge-base embeddings
   (:func:`embed_signature`, :func:`cluster_by_signature`) so that near-duplicate
   requests land in the same cluster even when their wording differs,
3. for every cluster with **5 or more occurrences**, proposes a reusable
   *playbook* — a templated plan carrying the tools and parameters that actually
   worked in the successful runs of that cluster — and writes it to
   ``proposals/playbooks_YYYY-MM-DD.yaml`` (:func:`propose_playbook`,
   :func:`write_playbooks`),
4. for any ``partial_success`` task, generates a root-cause hypothesis and a
   proposed rule change (retry policy, timeout, tool selection or prompt tweak)
   (:func:`hypothesize_root_cause`, :func:`propose_rule_change`).

Each playbook and each rule change is emitted as a review-queue entry requiring
human — or automated policy — approval before it is promoted into the active
rule set; nothing in this pass mutates the active rule set directly.

Finally the run emits a single markdown digest covering the day's clusters,
proposed playbooks, root-cause hypotheses and pending approvals to
``reports/daily_reflection.md`` (:func:`write_daily_report`).

Per-batch post-mortems
----------------------
:class:`ReflectionAgent` is a third pass that runs **after each task batch**
rather than on a schedule, so that expensive or low-confidence work is noticed
while it is still cheap to correct. For every task in the batch it checks two
triggers:

* the task's duration exceeds the **p95** for its ``task_type``
  (:func:`duration_p95`, computed over the trailing window of completed runs of
  the same type), **or**
* the planner's confidence for the task is below ``0.7``
  (:data:`CONFIDENCE_FLOOR`).

Either trigger is sufficient; a task that is both slow *and* low-confidence
produces a single post-mortem, not two.

For each triggered task the agent generates a short structured post-mortem::

    {
      "task_type": "web_research",
      "what_was_expensive": "112s wall clock, 3 retries of fetch_page",
      "suspected_cause": "planner confidence 0.42; no site-specific selector hint",
      "proposed_rule": "for web_research, prefer site_hint over generic crawl"
    }

The four keys are always present — ``what_was_expensive`` and
``suspected_cause`` are filled from the batch's timing and planner metadata, and
``proposed_rule`` is the actionable change the agent wants promoted
(:func:`post_mortem`).

Proposals are appended, one JSON object per line, to ``kb/proposals.jsonl``
(:func:`append_proposal`) and are surfaced by a new review command::

    kb review --pending   # lists unaccepted proposals from kb/proposals.jsonl

Accepting a proposal writes the rule into ``rules/auto/`` as a standalone file
(:func:`accept_proposal`), which the planner loads on its next run; rejecting
one marks the proposal ``rejected`` in place and leaves the rule set untouched.
Nothing in this pass mutates ``rules/auto/`` without an explicit accept.

To avoid review fatigue the pass is capped at :data:`MAX_PENDING_PROPOSALS`
(**5**) pending proposals per calendar day: once five unaccepted proposals are
already in the queue, further triggered tasks are counted but not written, and
the digest notes how many were suppressed. The counter resets at midnight
(:func:`pending_today`).