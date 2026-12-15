`kb distill` — candidate playbook promotion
--------------------------------------------

``kb distill [--since 7d] [--limit 200] [--min-occurrences 2] [--dry-run]``
batch-reads successful task traces from the run log, extracts
*(input pattern -> action sequence -> outcome)* triples via an LLM
summarization pass, and promotes every pattern observed at least
``--min-occurrences`` times into a ranked knowledge-base entry.

Each distilled entry contains:

* ``id``,
* ``trigger_pattern`` — the normalized input pattern,
* ``procedure`` — the ordered action sequence,
* ``provenance_task_ids`` — the run-log ids the entry was induced from,
* ``hit_count``,
* ``last_used``,
* ``confidence``.

Entries are deduplicated against existing entries by embedding cosine
similarity: a candidate whose ``trigger_pattern`` embedding scores
>0.92 against an existing entry is merged into it and that entry's
``hit_count`` is incremented rather than a duplicate being written.
Entries are ranked by ``hit_count`` and ``confidence`` before being
written to the knowledge base.

With ``--dry-run`` the triples, clusters, merges and ranked entries are
computed and reported but nothing is written to disk.

``kb distill --apply`` injects the promoted entries into the system
prompt for their matching task types.

The command is registered as a nightly cron job:

    kb distill --since 1d

so the currently-empty knowledge base accrues entries automatically
instead of requiring manual authoring.

``kb stats`` prints the entry count, coverage % (share of logged tasks
matched by an entry), and the top-10 uncovered task signatures.

    kb distill [--since 7d] [--limit 200] [--min-occurrences 2] [--dry-run]
    kb distill --apply
    kb distill --since 1d          # nightly cron
    kb stats