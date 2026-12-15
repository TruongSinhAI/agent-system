#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the Markdown pattern files in
`knowledge/`, fed by the extraction pipeline in `seed_extractor.py` and read
by the task executor before every run. Every subcommand reads and writes that
same tree and prints its result as a compact table.

Command groups
--------------
kb add <text> [--tags] [--source]
    Append a new entry to the store. `<text>` is the pattern body; `--tags`
    takes a comma-separated tag list used by retrieval and by `kb stats`, and
    `--source` records where the entry came from (a task id, a URL, a commit)
    so provenance survives later edits. Entries are written as one Markdown
    file per slug under `knowledge/`, seeded with `reuse_count = 0`.

    kb add "retry a failed migration before opening a new one" \\
        --tags migration,retry --source task-4181

kb search <query> [--top-k 5]
    Lexical retrieval over `knowledge/*.md` using BM25. Each row of the result
    table carries the entry slug, its score, and a snippet around the best
    matching span; `--top-k` caps the table (default 5). Archived entries under
    `knowledge/archive/` are excluded so pruned patterns stop competing.

    kb search "how do we handle a failed migration" --top-k 5

kb prune --older-than 90d --min-reuse 1
    Archive entries that have not matched a task in the given window (default
    `90d`, accepting `Nd`/`Nw`/`Nm`) *and* that were reused fewer than
    `--min-reuse` times (default 1). Pruning is a move, not a delete: the file
    is relocated to `knowledge/archive/`, so it leaves the retrieval index and
    stops appearing in `kb search`, but it keeps its slug and can be moved back
    by hand or by a later `kb add`. The command prints how many entries were
    archived and how many stay live.

    kb prune --older-than 90d --min-reuse 1

kb stats
    Print a compact summary of the store:

      * entry count, both live and archived,
      * the top 10 most reused entries ranked by `reuse_count`, i.e. by how
        often the entry was actually retrieved and cited in finished tasks,
      * the stale entries, i.e. those with `reuse_count` at or below the
        `--min-reuse` threshold and no match inside the `--older-than` window.

    The counts come from the same reuse records that retrieval scores against,
    so the table describes what the executor actually cited rather than what
    merely exists on disk.

    kb stats

Executor integration
--------------------
`kb search` is wired into the task executor's system-prompt builder: before
each task executes, the task statement is queried with `--top-k 5` and the
matching entries are injected into the system prompt as a `RELEVANT PRIOR ART`
block placed ahead of the task body. The entry IDs that were actually
retrieved are logged to the task's outcome record as they are injected, so
`reuse_count` is measured rather than guessed: those records are what `kb
stats` ranks its top-10 most reused entries on, what it lists as stale, and
what `kb prune` measures `--min-reuse` against.

Registration
------------
The `kb` group is registered in the main argparse/click tree alongside the
existing command groups, so it is reachable as `kb <subcommand>` from the same
top-level parser, with `add`, `search`, `prune`, and `stats` as its verbs.
The default output is a human-readable compact table; `--json` is accepted on
every subcommand for scripting.
"""