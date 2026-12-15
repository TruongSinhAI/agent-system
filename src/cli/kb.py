#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the JSON store maintained by
`seed_extractor.py`, accumulating the winning plans harvested from finished
tasks and making them available to the planner before it runs. Every
subcommand reads and writes that same JSON store and prints its result as a
compact table.

Command groups
--------------
kb search <query> [--top-k 5]
    Hybrid retrieval over the store -- the same path the planner uses.
    Candidates are recalled with BM25 over the keyword fields (signature and
    content), then re-ranked by cosine similarity against a cached embedding
    of the query, so repeated searches do not re-embed the corpus. Each row of
    the result table carries the entry id, its signature, the blended score,
    and a truncated preview; the reported score is
    `0.4 * bm25_norm + 0.6 * cosine`, i.e. lexical precision is kept as a
    minority signal while semantic similarity dominates. `--top-k` caps the
    table and `--min-score` suppresses rows below the retrieval threshold.

    kb search "how do we handle a failed migration" --top-k 5

kb stats
    Print a compact summary of the store:

      * entry count, both live and archived,
      * growth rate -- entries added per day over the trailing week,
      * the top 10 most reused signatures, ranked by how often they were
        cited in the outcome records of finished tasks,
      * hit rate -- the share of recent task intents that matched at least one
        entry above the retrieval threshold.

    The counts come from the same outcome records that retrieval scores
    against, so the table describes what the planner actually cited rather
    than what merely exists on disk.

    kb stats

kb promote <id>
    Mark an entry as canonical. Promotion raises the entry's retrieval weight
    so that it outranks near-duplicates on the same signature and is cited
    first when several entries cover the same ground; it does not change the
    stored content or the embedding. Promoting an already-canonical entry is a
    no-op that reports the current weight, which makes the verb safe to run
    from a script or from the daily review.

    kb promote 4182

kb prune --stale-days N
    Archive entries whose signature has not matched a task for N days
    (default 30). Pruning is a move, not a delete: archived entries leave the
    retrieval index and stop competing in `kb search`, but they remain in the
    store, keep their ids, and are still emitted by `kb export`, so a plan that
    turns out to matter again can be restored by promotion. The command prints
    how many entries were archived and how many stay live.

    kb prune --stale-days 30

kb export --format jsonl
    Serialize the store for backup, review, or hand-off. The `jsonl` format
    emits one JSON object per line -- id, signature, content, embedding,
    canonical flag, match counters, and last-matched timestamp -- with no
    wrapping array, so the output can be piped straight into `jq`, streamed
    into another process, or diffed line by line between runs.

    kb export --format jsonl > kb.jsonl

Planner integration
-------------------
The planner queries the knowledge base with the task statement before a task
executes and injects the top-matching stored winning plans into the system
prompt under a `prior art` section, canonical entries first. The signatures
that were actually cited in the final response are recorded in the task's
outcome record, so reuse is scored against real use: those records are what
`kb stats` ranks its top-10 signatures and its hit rate on, and what
`kb prune` measures staleness against.

Registration
------------
The `kb` group is registered in the main argparse/click tree alongside the
existing command groups, so it is reachable as `kb <subcommand>` from the same
top-level parser, with `search`, `stats`, `promote`, `prune`, and `export` as
its verbs. The default output is a human-readable compact table; `--json` is
accepted on every subcommand for scripting.
"""