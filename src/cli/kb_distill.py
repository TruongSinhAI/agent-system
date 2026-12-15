`kb distill` — candidate playbook promotion
--------------------------------------------

``kb distill [--min-count 5] [--window 7d]``
batch-reads ``knowledge/entries.jsonl``, clusters entries by task
signature, and emits ``knowledge/playbooks/<signature_slug>.md`` for
every cluster whose ``seen_count`` is at least ``--min-count``
(default 5). ``--window`` restricts the read to entries observed within
the trailing window.

Each emitted playbook contains:

* the canonical step sequence for the cluster,
* the most-used tools,
* median and p95 latency,
* median token cost,
* the top-3 variant prompts.

With ``--dry-run`` the clusters and candidate playbooks are computed and
reported but nothing is written to disk.

The command is registered in ``src/cli/registry.py`` so that it appears
in ``--help``.

    kb distill [--min-count 5] [--window 7d]
    kb distill --dry-run