#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the JSON store maintained by
`seed_extractor.py`, accumulating the winning plans harvested from finished
tasks and making them available to the planner before it runs. Every
subcommand reads and writes that same JSON store and prints its result as a
compact table.

Command groups
--------------
kb stats
    Print a compact summary of the store:

      * total entry count,
      * hit rate -- how often a stored plan was actually reused,
      * the top 20 most reused signatures,
      * stale entries -- those unused for more than 30 days.

    kb stats

kb search "<query>"
    Fuzzy signature lookup against the stored signatures. The query is
    matched against the index and the highest-scoring entries are printed
    together with the stored winning plan for each, so the retriever can be
    validated before agents start depending on it.

    kb search "how do I retry a flaky deploy"
    kb search "rotate credentials"

kb promote <task_id>
    Manually promote a specific task's plan into the KB as the canonical
    entry for its signature. This is the escape hatch for know-how that the
    automatic extractor missed or under-weighted; promoting is idempotent,
    so re-running against the same task replaces the existing entry rather
    than duplicating it.

    kb promote 7f3c1a90

kb prune --older-than <days> --min-hits <n>
    Retire low-value entries: anything older than `--older-than` days that
    has been hit fewer than `--min-hits` times is dropped from the store.
    Entries that are still being reused are left alone regardless of age.

    kb prune --older-than 30 --min-hits 3

Planner integration
-------------------
The planner queries the knowledge base with the task statement before a task
executes and injects the top-matching stored winning plans into the system
prompt under a `prior art` section. The signatures that were actually cited
in the final response are recorded in the task's outcome record, so reuse is
scored against real use. Those outcome records are what `kb stats` reports
the hit rate and top-20 signatures on, what `kb prune` scores staleness
against, and what `seed_extractor.py` harvests.

Registration
------------
The `kb` group is registered in the main argparse entrypoint alongside the
existing command groups, so it is reachable as `kb <subcommand>` from the
same top-level parser. The default output is a human-readable compact
table; `--json` is accepted on every subcommand for scripting.
"""