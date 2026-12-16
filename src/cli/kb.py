#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/__main__.py` so it appears in `--help` alongside the other
top-level commands. It owns the knowledge store in `knowledge/base.jsonl`
(one JSON object per line, each carrying `id`, `key`, `value`, `tags`,
`status`, `hit_count`, `last_used`, and `created_at`) and exposes exactly
six subcommands:

    python -m src.cli kb add <key> <value> [--tags a,b]
        Ingest one entry. `<key>` is the lookup name and `<value>` is the
        rule body that gets injected into prompts; `--tags a,b` takes the
        comma-separated tags to file it under. The entry is appended to
        `knowledge/base.jsonl` with a freshly minted id, `status` set to
        `candidate`, and `created_at` stamped to now.

    python -m src.cli kb search <query>
        Retrieve against `<query>` using BM25 over the concatenation of
        each entry's `key` and `value` fields, returning the top 3 hits.
        Each hit is printed as its score followed by its entry id, its
        `key`, and its reuse `hit_count`, highest score first.

    python -m src.cli kb list --tag X --limit 20
        Enumerate the store. `--tag X` restricts the listing to entries
        tagged `X`, and `--limit 20` caps the output at that many rows.
        With neither flag every entry is listed, up to the default limit,
        one per line, newest first.

    python -m src.cli kb promote <id>
        Promote the entry named by `<id>` from `candidate` to
        `confirmed`, making it eligible for injection into prompts and
        exempt from the stale-entry sweep.

    python -m src.cli kb stats
        Print the store census: the top 10 most-hit entries by
        `hit_count`, and the stale entries, defined as those unused for
        30 days or more measured from `last_used`.

    python -m src.cli kb export --format md > KNOWLEDGE.md
        Serialize the whole store to a single document. `--format md`
        emits one section per entry with its `key` as the heading and its
        `value`, tags, and status beneath, suitable for redirecting into
        `KNOWLEDGE.md`.

`kb search` is also wired into the agent's pre-task hook: before
execution, the top 3 matching entries are injected into the system
prompt, and the entries that were injected are logged on the task record
so retrieval is auditable after the fact.