Weekly PatternMiner agent.

Clusters the trailing window of successful task traces by *task type* and
*parameter signature*, looks for tool-call orderings that repeat across at
least ``MIN_SEQUENCE_COUNT`` tasks, and emits each repeatable ordering as a
candidate knowledge entry (a "proposal") under ``knowledge/proposals/``.

Every proposal carries a diff-style preview of the markdown that would be
promoted, so a human can review it before it becomes knowledge.  Proposals are
resolved with the knowledge-base CLI::

    kb accept <proposal-id>
    kb reject <proposal-id> --reason "one-off migration, not repeatable"

Rejections are appended to ``knowledge/rejections.jsonl`` and are honoured on
every subsequent run: a signature that has already been rejected is never
re-proposed unless the rejection is removed.

The agent also runs nightly.  Each run clusters the trailing window of
``kb/entries`` and ``metrics/`` by *prompt_hash similarity* and *tool-call
sequence*, then writes the five most recurring task patterns -- with their
average cost and average duration -- to
``kb/entries/_insights/<YYYY-MM-DD>.md``::

    python -m src.agents.pattern_miner mine --window 7d
    python -m src.agents.pattern_miner insights --list
    python -m src.agents.pattern_miner accept prop-foo-bar-1a2b3c4d
    python -m src.agents.pattern_miner reject prop-foo-bar-1a2b3c4d --reason "..."

The three highest-ranked insights are injected into the planning agent's
system prompt as *soft guidance* (see :func:`render_soft_guidance`); they are
advisory hints, never hard constraints, so the planner may still deviate when
the trace argues for it.

On top of that, a **weekly pattern-mining agent** is invoked as::

    python -m src.agents.pattern_miner --window 7d

It clusters the task log entries in the window by *prompt_signature* and
*tool_sequence*, detects any signature occurring ``>= 5`` times, and for each
frequent cluster:

  1. extracts the common parameter template (the literal prefix/suffix shared
     by every member of the cluster, with the varying slots replaced by
     ``{placeholder}`` markers)
  2. computes the median duration of the cluster
  3. emits a candidate ``recipe`` object of the shape::

         {
           "name": "...",
           "trigger_pattern": "...",
           "parameterized_steps": ["...", "..."],
           "success_rate": 0.94,
           "sample_count": 12,
           "median_duration_ms": 1840
         }

Candidates are written to ``proposals/recipes_pending.jsonl`` (one JSON object
per line, appended in cluster order) and the run prints a diff-ready summary --
a unified diff of the recipe block that would be added to
``knowledge/base.jsonl`` -- so the change can be reviewed before promotion.

Promotion is opt-in::

    python -m src.agents.pattern_miner --promote --min-samples 10

which moves accepted candidates into ``knowledge/base.jsonl`` as
``type='recipe'``.  Only candidates whose ``sample_count`` is at least
``MIN_SAMPLES`` (10 by default) are eligible; the rest stay pending for the
next window.

The same run also feeds the **weekly improvement job**, which reads the ledger
and writes ``reports/improvement_proposals_<date>.md``.  It reports:

  1. task types whose ``degraded_rate`` exceeds ``DEGRADED_RATE_THRESHOLD``
  2. ``prompt_hash`` clusters with more than ``PROMPT_CLUSTER_MIN_OCCURRENCES``
     occurrences (candidates for templating)
  3. the tools contributing the most retries and latency
  4. the cost-per-task trend across the window
  5. three ranked proposals, each with a ``type``, a ``target_file`` and an
     ``expected impact``

The same run refreshes the ``dashboard/widgets/health.py`` widget, which
renders success_rate, degraded_rate, p95 latency and cost-per-task
sparklines::

    python -m src.agents.pattern_miner --window 7d
    python -m src.agents.pattern_miner weekly --window 7d

Finally, a second **offline rule-mining agent** is invoked as::

    sys mine --since 30d

It reads ``knowledge/base.jsonl`` and ``metrics/history.csv`` and emits
candidate rules to ``proposals/pending.jsonl``.  Each candidate is a JSON
object of the shape::

    {
      "rule_text": "...",
      "supporting_entries": ["ent-...", "ent-..."],
      "lift": 2.41,
      "proposed_target": "rules/approved.jsonl",
      "status": "pending"
    }

A rule is proposed when a *tag* or *task_type* combination appears in more than
``RULE_MIN_SUPPORT`` entries with a consistent ``action_taken`` and no recorded
correction.  Nothing is promoted automatically: a human approves a candidate
with::

    sys proposals approve <id>

which appends the rule to ``rules/approved.jsonl`` and writes the source entry
ids back into the rule so every approved rule stays traceable to the entries
that justified it.

A third job runs **nightly at 02:00**.  It reads only the day's task records,
groups them by ``task_type``, and clusters the remaining records by *prompt
similarity* using TF-IDF over normalized prompts (cosine similarity, greedy
assignment against the running cluster centroid).  Any cluster with at least
``PATTERN_MIN_CLUSTER_SIZE`` occurrences is promoted into
``knowledge/base.jsonl`` as an entry of kind ``'pattern'`` carrying the
cluster centroid prompt, the shared tool sequence and the median duration::

    kb patterns --date 2024-05-14

Side effects:
  * writes one markdown proposal per detected pattern under
    ``knowledge/proposals/``
  * writes ``kb/entries/_insights/<date>.md`` with the top
    ``INSIGHTS_TOP_N`` recurring patterns
  * writes ``reports/improvement_proposals_<date>.md`` with the five weekly

A fourth job is the **nightly pattern miner**, scheduled as ``0 3 * * *`` and
invoked as::

    sysctl mine --since 24h

It reads ``logs/telemetry.jsonl``, groups the tasks by *task type* and
*tool-call sequence*, and for any group with at least ``PLAYBOOK_MIN_OCCURRENCES``
(5) occurrences emits a candidate playbook: the shared tool sequence, the
average latency of the group and the prompt fragment used.  Candidates are
appended to ``knowledge/candidates.jsonl`` as JSON objects of the shape::

    {
      "id": "cand-...",
      "task_type": "...",
      "tool_sequence": ["...", "..."],
      "avg_latency_ms": 1840,
      "prompt_fragment": "...",
      "occurrences": 7,
      "total": 23,
      "confidence": 0.30,
      "status": "candidate"
    }

where ``confidence`` is ``occurrences / total`` for