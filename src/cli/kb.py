#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over a JSONL store (`base.jsonl`)
that accumulates reusable know-how from finished tasks and makes it
available to the planner before it runs.

Command groups
--------------
kb stats [--json]
    Print a formatted summary of the store:

      * total entry count,
      * growth per day (entries added per day over the trailing window),
      * the most frequent tags,
      * stale entries -- those not retrieved for more than 30 days.

    kb stats
    kb stats --json

kb search "<query>" [--top-k 5] [--json]
    Hybrid retrieval: lexical BM25 over `base.jsonl` blended with an
    embedding similarity score over the stored vectors, so short queries
    still match entries that phrase things differently. Returns the top-k
    entries with their score, tags, and entry IDs.

    kb search "how do I retry a flaky deploy" --top-k 5
    kb search "rotate credentials" --top-k 3 --json

kb add --text "..." --tags a,b [--json]
    Append a new entry to `base.jsonl` with the given text and tag list.
    Tags are split on commas, lowercased, and de-duplicated; the entry is
    indexed immediately so it is retrievable on the next search.

    kb add --text "always drain connections before a blue/green swap" \\
           --tags deploy,runbook
    kb add --text "retry with jitter, max 3 attempts" --tags retry --json

kb promote --task-id <id> [--json]
    Manually promote a completed task into a durable rule. The task's
    steps and observations are distilled into a rule entry and appended to
    the store, marked as promoted with the originating task ID recorded as
    provenance.

    kb promote --task-id t_0182
    kb promote --task-id t_0044 --json

kb export [--format md] [--out PATH] [--json]
    Serialize the store for hand-off. The default `--format md` renders the
    entries as a human-readable Markdown document, suitable for redirecting
    into `KNOWLEDGE.md`; `--out` writes to a file instead of stdout.

    kb export --format md > KNOWLEDGE.md
    kb export --format md --out KNOWLEDGE.md

Planner integration
-------------------
`kb search` is wired into the task planner: before a task executes, the
planner queries the knowledge base with the task statement and injects the
top-3 matching entries into the system prompt under a `prior art` section.
The entry IDs that were actually cited in the final response are recorded
in the task's outcome record, so retrieval can be scored against real use.

Registration
------------
The `kb` group is registered in `src/cli/main.py` alongside the existing
command groups. Every subcommand accepts `--json` for scripting; the
default output is human-readable.
"""