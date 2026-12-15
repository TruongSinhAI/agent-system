`kb distill` — candidate playbook promotion
--------------------------------------------

``kb distill [--since 7d] [--min-occurrences 5] [--limit 50] [--dry-run] [--write]``
mines the last N successful task traces (default 7 days) and writes
reusable knowledge entries.

Implementation:

1. read the trace store at ``data/traces/*.jsonl``;
2. group tasks by normalized signature
   (``task_type`` + tool sequence + input schema hash);
3. for clusters with ``>= --min-occurrences`` occurrences and 100%
   success, emit an entry with fields
   ``{id, signature, task_type, winning_tool_sequence,
   params_that_worked, avg_latency_ms, avg_tokens, source_trace_ids,
   confidence = occurrences / (occurrences + 10), created_at}``;
4. dedupe against existing entries by ``signature`` and update counts
   instead of duplicating;
5. flags: ``--since 7d``, ``--min-occurrences 5``, ``--dry-run``,
   ``--limit 50``, and ``--write`` to ``data/kb/entries.jsonl``.

Print a summary table of the top 10 clusters by frequency.

With ``--dry-run`` the clusters and candidate entries are computed and
reported but nothing is written to disk; entries are only persisted when
``--write`` is given.

The command is registered in ``src/cli/registry.py`` so that it appears
in ``--help``.

    kb distill --since 7d --min-occurrences 5
    kb distill --limit 50 --write
    kb distill --dry-run