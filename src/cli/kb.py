#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over `knowledge/base.jsonl`, fed by the
extraction pipeline in `seed_extractor.py` and read by the planner before every
run. Every subcommand reads and writes that same tree and prints its result as
a compact table.

Command groups
--------------
kb search "<query>" --k 5
    Hybrid retrieval over `knowledge/base.jsonl`. Each entry is scored twice and
    the two scores are fused: a BM25 pass over the entry's text and tags for
    lexical matches, and a vector cosine pass over the entry embedding when an
    embedding backend is configured (BM25 alone otherwise, so the same
    invocation works offline and online). `--k` caps the result table at the
    top `k` matches (default 5); each row carries the entry id, the fused score,
    which of the two passes contributed it, and a snippet around the best
    matching span, so every hit is traceable back to its provenance id.

    kb search "how do we handle a failed migration" --k 5

kb add --text "<text>" --tags <tag,...>
    Append a new entry to `knowledge/base.jsonl`, assigning it a fresh entry id
    and stamping it with the current timestamp. `--text` is the entry body and
    `--tags` is a comma-separated tag list; the tags are indexed by both
    retrieval passes, so the entry is reachable by `kb search` immediately and
    counted by `kb stats` under its top tags.

    kb add --text "retry a failed migration before rolling back" --tags migration,safety

kb promote <entry_id> --to-playbook
    Lift a single entry into `playbooks/learned_playbooks.md` so that it is
    injected into every task's system prompt as an always-on instruction rather
    than being retrieved on demand. `--to-playbook` names the playbook block the
    entry is appended under; promoting is idempotent, so re-running it on the
    same `entry_id` refreshes the block instead of duplicating it. The entry
    stays in `knowledge/base.jsonl` and remains retrievable by `kb search`.

    kb promote kb-0142 --to-playbook migration-safety

kb stats
    Print a compact summary of the store:

      * entry count,
      * growth rate, i.e. entries added per day over the observed window,
      * the top 10 recurring tags, ranked by how often each tag appears across
        the store,
      * the stale-entry count, i.e. entries whose last access is more than 30
        days ago.

    The counts come from the same access records that retrieval scores against,
    so the table describes what the planner actually cited rather than what
    merely exists on disk.

    kb stats

kb export --format md > KNOWLEDGE.md
    Render the whole store as one document. `--format md` (the only format
    today) emits a Markdown file with one section per entry, headed by the
    entry id and its tags, so the file can be checked in and read without the
    CLI. Redirect the stdout to write it.

    kb export --format md > KNOWLEDGE.md

Planner integration
-------------------
`kb search` is wired into the planner: before each task executes, the task
statement is searched with `--k 5` and the top-3 retrieved entries are injected
into the system prompt as a `RELEVANT PRIOR WORK` block placed ahead of the task
body, followed by the always-on playbooks promoted with `kb promote
--to-playbook`. The entry IDs that were actually injected are logged to the
task's outcome record, so access recency is measured rather than guessed: those
records are what `kb stats` counts as stale past the 30-day window and what its
growth rate is computed over.

Registration
------------
The `kb` group is registered in the main argparse/click tree alongside the
existing command groups, as `main.kb`, so it is reachable as `kb <subcommand>`
from the same top-level parser, with `search`, `add`, `promote`, `stats`, and
`export` as its verbs. The default output is a human-readable compact table;
`--json` is accepted on every subcommand for scripting.
"""