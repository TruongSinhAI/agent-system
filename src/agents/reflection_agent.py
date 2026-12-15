Scheduled reflection agent.

Invoked by cron as::

    python -m src.agents.reflection_agent --window 24h

What it does
------------
1. Loads every task recorded in the last ``--window`` (default ``24h``) and
   clusters them by ``(tool_chain_hash, task_type)``.
2. For every cluster with ``n >= MIN_CLUSTER_SIZE`` (default 5) it asks the LLM
   to identify the dominant step pattern and emits a *candidate playbook*.
3. For every ``task_type`` whose ``retry_rate > 20%`` or whose mean
   ``quality_score < 0.7`` it emits a *friction report* containing the failing
   step and a proposed rule / prompt change.
4. Candidate playbooks are written to ``knowledge_base.db`` with
   ``status='pending_review'``; friction reports are appended to
   ``reports/friction_<YYYY-MM-DD>.md``.

Promotion / rejection of candidates is handled by the knowledge-base CLI::

    python -m src.cli.kb promote <entry_id>   # status -> 'active'
    python -m src.cli.kb reject  <entry_id>   # status -> 'rejected'

The status-transition helpers used by that CLI live in this module
(:func:`promote_entry`, :func:`reject_entry`) so the review workflow and the
agent share one implementation.

Nightly reflection
------------------
The same clustering pass powers the nightly reflection run, normally invoked
through the agent entry point::

    agent reflect --window 24h

A reflection run

* clusters the window's task *signatures* (``(tool_chain, task_type)``),
* keeps the :data:`TOP_INTENTS` highest-frequency intents,
* for each of those intents
  1. synthesises the best-performing plan from the successful runs
     (:func:`synthesize_plan`),
  2. drafts a candidate knowledge-base procedure entry
     (:func:`draft_candidate`),
  3. flags the intent as ``needs optimization`` when the spread of duration or
     token cost is too high (:func:`needs_optimization`),
* writes a human-readable report to
  ``reports/reflection-YYYY-MM-DD.md`` (:func:`write