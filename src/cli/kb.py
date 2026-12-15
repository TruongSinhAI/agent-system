#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the Markdown pattern files in
`knowledge/`, fed by the extraction pipeline in `seed_extractor.py` and read
by the planner before every task. Every subcommand reads and writes that same
tree and prints its result as a compact table.

Command groups
--------------
kb ingest [--since 7d] [--dry-run]
    Run the extraction pipeline over the task corpus and append the resulting
    pattern entries to the store. `--since` bounds the window (default `7d`,
    accepting `Nd`/`Nw`/`Nm`) so a run only looks at tasks finished since that
    point; `--dry-run` reports what would be written without touching
    `knowledge/`. Clusters whose `seen_count` has grown by less than 3 since
    the last ingest are skipped, which keeps one-off phrasings out of the
    store and leaves the index small enough to scan linearly. The command
    prints how many entries were appended, updated, and skipped.

    kb ingest --since 7d
    kb ingest --since 30d --dry-run

kb search <query> [--top-k 5]
    Lexical retrieval over `knowledge/*.md` using BM25. Each row of the result
    table carries the entry slug, its score, and a snippet around the best
    matching span; `--top-k` caps the table (default 5). Archived entries under
    `knowledge/archive/` are excluded so pruned patterns stop competing.

    kb search "how do we handle a failed migration" --top-k 5

kb prune --stale-days 90
    Archive entries that have not matched a task in the given window (default
    90 days). Pruning is a move, not a delete: the file is relocated to
    `knowledge/archive/`, so it leaves the retrieval index and stops appearing
    in `kb search`, but it keeps its slug and can be moved back by hand or by a
    later ingest. The command prints how many entries were archived and how
    many stay live.

    kb prune --stale-days 90

kb stats
    Print a compact summary of the store:

      * entry count, both live and archived,
      * the top 10 clusters ranked by `seen_count`, i.e. by how often the
        pattern has actually been cited in finished tasks,
      * the oldest and newest entry, so the age of the corpus is visible.

    The counts come from the same cluster records that retrieval scores
    against, so the table describes what the planner actually cited rather
    than what merely exists on disk.

    kb stats

Planner integration
-------------------
`kb search` is wired into the agent's system-prompt builder: before each task
executes, the task statement is queried with `--top-k 3` and the three
matching patterns are injected into the prompt as a `RELEVANT PRIOR ART` block
placed ahead of the task body. The slugs that were actually cited in the final
response are recorded in the task's outcome record, so reuse is scored against
real use: those records are what `kb stats` ranks its top-10 clusters on and
what `kb prune` measures staleness against.

Registration
------------
The `kb` group is registered in the main argparse/click tree alongside the
existing command groups, so it is reachable as `kb <subcommand>` from the same
top-level parser, with `ingest`, `search`, `prune`, and `stats` as its verbs.
The default output is a human-readable compact table; `--json` is accepted on
every subcommand for scripting.
"""