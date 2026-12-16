`kb distill` — candidate knowledge promotion
--------------------------------------------

``kb distill [--days 7] [--min-occurrences 3]``
scans the task-outcome log for the last N days (default 7) and emits
candidate knowledge entries for recurring patterns.

Implementation:

1. read the task-outcome log;
2. cluster tasks by normalized intent using embedding similarity
   (threshold ``0.82``);
3. for any pattern seen ``>= --min-occurrences`` times, emit a candidate
   entry with fields: pattern signature, canonical step sequence, tools
   used, average duration and average tokens, and a one-line heuristic;
4. write candidates to ``knowledge/candidates.jsonl``.

Print a summary table of the top clusters by frequency.

Curation is done with the ``promote``/``reject`` subcommand:

    kb promote <id>
    kb reject <id>

``kb promote <id>`` moves a curated candidate from
``knowledge/candidates.jsonl`` into ``knowledge/base.jsonl``;
``kb reject <id>`` discards it.

``kb distill`` — playbook distillation from patterns
----------------------------------------------------

``kb distill [--min-hits 3] [--window 30d]``

Reads ``knowledge/patterns.jsonl``, restricts entries to those inside the
``--window`` lookback (default ``30d``), and groups them by ``task_type``.
For every group whose ``hit_count >= --min-hits`` (default 3) it writes a
distilled playbook to ``knowledge/playbooks/<task_type>.md``.

Each playbook contains:

* the canonical prompt template for that task type;
* the most common successful tool chain (by observed success rate);
* median and p95 duration;
* observed failure modes.

``kb distill`` — trace mining into the knowledge base
-----------------------------------------------------

``kb distill [--traces 200] [--since 7d] [--apply] [--dry-run]``

Mines the last N successful task traces (default 200) and writes distilled
knowledge entries into the KB.

Implementation:

1. read traces from ``traces/*.jsonl``;
2. cluster by task-type signature (normalized prompt embedding +
   tool-call sequence);
3. for clusters with ``>= 3`` occurrences, emit an entry with fields
   ``{pattern, winning_tool_sequence, avg_latency, avg_tokens,
   success_count, sample_trace_ids, created_at}``;
4. dedupe against the existing KB via cosine similarity ``> 0.92``;
5. print a diff table and require ``--apply`` to commit.

Flags:

* ``--dry-run`` — compute and print the diff table without committing;
* ``--since 7d`` — restrict mining to traces newer than the given window.

``kb stats``
------------

``kb stats`` prints, from the same module:

* total entry count in ``knowledge/patterns.jsonl``;
* the top 10 task types by volume;
* playbook coverage percentage (task types with a playbook in
  ``knowledge/playbooks/`` over task types with at least one entry).

Registration
------------

Both ``distill`` and ``stats`` are registered in the main CLI entrypoint
alongside the existing commands.