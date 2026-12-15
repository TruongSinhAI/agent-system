`kb distill` — candidate playbook promotion
--------------------------------------------

``kb distill [--days 7] [--limit 200] [--dry-run]`` batch-reads historical
successful task logs, clusters them by ``task_signature`` using
normalized-token similarity, and emits a distilled natural-language
*playbook* entry for every cluster whose ``seen_count`` is at least 3.

Each playbook entry contains:

* the **goal**,
* the **required tools**,
* the **ordered steps**,
* the **known pitfalls**,
* the **average duration**.

Entries are written to ``knowledge/playbooks/*.md`` with frontmatter
``{signature, seen_count, avg_duration_ms, last_validated}``. With
``--dry-run`` the clusters and entries are computed and reported but nothing
is written to disk.

``kb distill --apply`` injects the promoted playbooks into the system prompt for
their matching task types.

``kb stats`` prints the playbook entry count, coverage % (share of logged tasks
matched by a playbook), and the top-10 uncovered task signatures.

    kb distill [--days 7] [--limit 200] [--dry-run]
    kb distill --apply
    kb stats