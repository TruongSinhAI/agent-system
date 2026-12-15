#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the JSON store maintained by
`seed_extractor.py`, accumulating the winning plans harvested from finished
tasks and making them available to the planner before it runs. Every
subcommand reads and writes that same JSON store and prints its result as a
compact table.

Command groups
--------------
kb seed --source <path|url|git>
    Bulk-import existing documentation -- docs trees, runbooks, READMEs --
    into the KB. Sources are split into overlapping chunks, embedded with the
    local embedding backend, and stored as entries whose signature is derived
    from the chunk's heading path, so retrieval can match on both wording and
    document structure. Re-seeding the same source is idempotent: chunk
    identity is content-addressed, so unchanged material replaces its previous
    entry instead of duplicating it.

    A `--source` value may be a filesystem path, an `http(s)` URL, or a git
    repository reference. The `--from-task-logs` flag additionally points the
    seeder at the system's own task logs, so historical successes are
    backfilled into the KB rather than only being collected forward from new
    runs; those harvested plans are indexed alongside imported documents and
    are weighted by how often they were reused.

    kb seed --source ./docs
    kb seed --source https://example.com/runbooks --from-task-logs
    kb seed --source git+https://example.com/repo.git#main

kb stats
    Print a compact summary of the store:

      * total entry count,
      * coverage % -- the share of recent task intents that matched at least
        one entry above the retrieval threshold,
      * the top 20 most reused entries,
      * stale entries -- those unused for more than 30 days.

    kb stats

kb gaps --limit 20
    List task-intent clusters that returned zero or near-zero KB matches, most
    frequent first. Each line reports the cluster's representative phrasing,
    the number of tasks that fell into it, and its best (but insufficient)
    match score, making it the shortest list of topics that still need to be
    written down -- either by seeding the right document or by promoting a
    plan from a finished task.

    kb gaps --limit 20

kb export --format json|markdown
    Serialize the store for backup, review, or hand-off. `json` emits the raw
    records including embeddings; `markdown` emits one section per signature
    with the stored winning plan rendered as text, suitable for committing
    into a repository as human-editable documentation.

    kb export --format markdown > KB.md

Planner integration
-------------------
The planner queries the knowledge base with the task statement before a task
executes and injects the top-matching stored winning plans into the system
prompt under a `prior art` section. The signatures that were actually cited
in the final response are recorded in the task's outcome record, so reuse is
scored against real use. Those outcome records are what `kb stats` reports
coverage and top entries on, what `kb gaps` clusters into uncovered intents,
and what `seed_extractor.py` harvests.

Registration
------------
The `kb` group is registered in the main argparse entrypoint alongside the
existing command groups, so it is reachable as `kb <subcommand>` from the
same top-level parser. The default output is a human-readable compact table;
`--json` is accepted on every subcommand for scripting.
"""