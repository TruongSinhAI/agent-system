#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over a JSONL store (`base.jsonl`)
that accumulates reusable know-how from finished tasks and makes it
available to the planner before it runs.

Command groups
--------------
kb search "<query>" [--top-k 5] [--json]
    Embedding retrieval over the knowledge base. The query is embedded and
    matched against the stored vectors, returning the highest-confidence
    entries with their text, the source task id they were distilled from,
    and the confidence score. This doubles as a retrieval preview so the
    retriever can be validated before agents start depending on it.

    kb search "how do I retry a flaky deploy" --top-k 5
    kb search "rotate credentials" --top-k 3 --json

kb add "<text>" [--tags a,b] [--confidence 0.8] [--json]
    Manually seed a new entry into `base.jsonl`. Tags are split on commas,
    lowercased, and de-duplicated; `--confidence` records how much the
    entry should be trusted when it is surfaced to the planner. The entry
    is indexed immediately so it is retrievable on the next search.

    kb add "always drain connections before a blue/green swap" \\
           --tags deploy,runbook --confidence 0.8
    kb add "retry with jitter, max 3 attempts" --tags retry --json

kb stats [--json]
    Print a formatted summary of the store:

      * total entry count,
      * growth over time -- entries added per day/week,
      * entries by type and the top task types feeding the store,
      * the top 10 most-retrieved entries,
      * stale entries -- those unused for more than 90 days.

    kb stats
    kb stats --json

kb seed [--from-history] [--days 30] [--json]
    Backfill the knowledge base from existing task logs using the same
    PostTaskIngestor logic that runs after a task completes, so historical
    know-how is not lost. `--from-history` selects the log source and
    `--days` bounds how far back the harvest reaches (default 30). Entries
    already present are skipped, making the command idempotent.

    `kb seed --from-history --days 30` is wired as a one-time bootstrap on
    first start of the pipeline, so the knowledge base does not begin from
    zero and the first planner run already has prior art to draw on.

    kb seed --from-history --days 30
    kb seed --from-history --days 90 --json

kb export [--format json] [--json]
    Dump the store for backup or inspection. `--format json` emits the full
    JSONL payload as a single JSON document; other formats may be added
    later without changing the caller.

    kb export --format json > base.backup.json

kb prune [--older-than 90d] [--dry-run] [--json]
    Remove entries older than the given age. `--dry-run` reports what would
    be deleted without touching `base.jsonl`, so the prune can be reviewed
    before it is applied.

    kb prune --older-than 90d --dry-run
    kb prune --older-than 90d

Planner integration
-------------------
`kb search` is wired into the task planner: before a task executes, the
planner queries the knowledge base with the task statement and injects the
top-3 matching entries into the system prompt under a `prior art` section.
The entry IDs that were actually cited in the final response are recorded
in the task's outcome record, so retrieval can be scored against real use.
Those outcome records are what `kb stats` reports on and what `kb seed`
harvests on the bootstrap pass.

Registration
------------
The `kb` group is registered in `src/cli/main.py` alongside the existing
command groups. Every subcommand accepts `--json` for scripting; the
default output is human-readable.
"""