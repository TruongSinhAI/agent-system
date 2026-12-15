#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over `knowledge/base.jsonl`, fed by the
extraction pipeline in `seed_extractor.py` and read by the task executor before
every run. Every subcommand reads and writes that same tree and prints its
result as a compact table.

Command groups
--------------
kb query "<text>" -k 5
    Retrieval over `knowledge/base.jsonl`. The query string is scored against
    every entry with TF-IDF cosine similarity when no embedding backend is
    configured, and with embedding cosine similarity when one is, so the same
    invocation works offline and online. `-k` caps the result table at the top
    `k` entries (default 5); each row carries the entry id, its score, and a
    snippet around the best matching span.

    kb query "how do we handle a failed migration" -k 5

kb stats
    Print a compact summary of the store:

      * entry count,
      * growth rate, i.e. entries added per day over the observed window,
      * the top 10 recurring `task_type` values, ranked by how often the
        entry's `task_type` field appears across the store,
      * the stale-entry count, i.e. entries whose last access is more than 30
        days ago.

    The counts come from the same access records that retrieval scores
    against, so the table describes what the executor actually cited rather
    than what merely exists on disk.

    kb stats

kb promote <entry_id> --rule
    Lift a single entry into `rules/learned_rules.md` so that it is injected
    into every task's system prompt as an always-on rule rather than being
    retrieved on demand. `--rule` names the rule block the entry is appended
    under; promoting is idempotent, so re-running it on the same `entry_id`
    refreshes the block instead of duplicating it. The entry stays in
    `knowledge/base.jsonl` and remains retrievable by `kb query`.

    kb promote kb-0142 --rule migration-safety

kb export --format md > KNOWLEDGE.md
    Render the whole store as one document. `--format md` (the only format
    today) emits a Markdown file with one section per entry, headed by the
    entry id and its `task_type`, so the file can be checked in and read
    without the CLI. Redirect the stdout to write it.

    kb export --format md > KNOWLEDGE.md

Executor integration
--------------------
`kb query` is wired into the task executor's system-prompt builder: before
each task executes, the task statement is queried with `-k 5` and the matching
entries are injected into the system prompt as a `RELEVANT PRIOR ART` block
placed ahead of the task body, followed by the always-on rules promoted with
`kb promote --rule`. The entry IDs that were actually retrieved are logged to
the task's outcome record as they are injected, so access recency is measured
rather than guessed: those records are what `kb stats` counts as stale past
the 30-day window and what its growth rate is computed over.

Registration
------------
The `kb` group is registered in the main argparse/click tree alongside the
existing command groups, as `main.kb`, so it is reachable as `kb <subcommand>`
from the same top-level parser, with `query`, `stats`, `promote`, and `export`
as its verbs. The default output is a human-readable compact table; `--json`
is accepted on every subcommand for scripting.
"""