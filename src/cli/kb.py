#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the entry tree in
`knowledge/entries/`, one JSON file per entry, read by the planner before
every run and written by the extraction pipeline as well as by hand. Every
subcommand reads and writes that same tree and prints its result as a
compact table, except `kb query`, which can emit JSON so an agent can call
it programmatically. The group is reachable from the main entrypoint as
`python -m src.cli kb ...`.

Command groups
--------------
python -m src.cli kb add <text> [--tag T] [--confidence 0-1]
    Write one entry by hand, bypassing the extraction pipeline. `<text>` is
    stored verbatim as the entry body with no truncation, `--tag T` may be
    repeated to attach any number of tags, and `--confidence 0-1` pins the
    entry's confidence explicitly instead of inheriting the value the
    extractor computed. An entry written this way enters the store as
    `candidate` with a zero hit count until retrieval cites it, so manually
    added context is held to the same promotion path as extracted context
    rather than being trusted on arrival.

    python -m src.cli kb add "Re-run the failed step before opening a new
    task; the retry counter is per-step, not per-task." --tag retry --tag
    rollback --confidence 0.9

python -m src.cli kb query <text> [--top-k 5] [--json]
    Rank the store against a query and return the top-k entries, each with
    its score and its verification status. Ranking is hybrid: a BM25 pass
    over the indexed fields produces a shortlist, and when the embedding
    model is available that shortlist is reranked by cosine similarity so
    stems, word order and near synonyms all count. `--top-k 5` bounds the
    result to the five best matches, which is the default and is what the
    planner asks for before a run. `--json` prints the same result as a JSON
    array of `{id, score, status, tags, body}` objects instead of the table,
    which is the form agents consume when they call the CLI from a tool.

    python -m src.cli kb query "rollback after a failed retry" --top-k 5
    python -m src.cli kb query "retry budget" --top-k 3 --json

python -m src.cli kb stats
    Print a compact summary of the store:

      * entry count, i.e. how many entry files the store holds,
      * tag distribution, i.e. how many entries carry each tag,
      * oldest entry and newest entry, i.e. the creation timestamps of the
        first and last rows written, so the age of the corpus is visible,
      * average confidence, i.e. the mean of the per-entry confidence
        values,

    The counts come from the same tree that retrieval scores against, so the
    table describes what the planner can actually cite rather than what is
    merely present on disk.

    python -m src.cli kb stats

python -m src.cli kb prune --older-than 90d --min-confidence 0.4
    Drop entries that have stopped earning their place. `--older-than 90d`
    bounds the sweep to entries whose last use is older than the given
    window and `--min-confidence 0.4` spares anything the store still trusts,
    so an old but well-supported rule survives while an unused, low-confidence
    one is removed. Pruned entries are moved aside rather than deleted, and
    the command prints how many it removed per tag so the operator can see
    what the sweep cost.

    python -m src.cli kb prune --older-than 90d --min-confidence 0.4

Wiring
------
The group is registered on the main CLI parser alongside the other command
groups, so it is invoked as `python -m src.cli kb <subcommand> ...` and is
also reachable as `agent kb <subcommand> ...` from the packaged entrypoint.
`kb query --json` is the only machine-readable output; every other
subcommand prints the human table.

Daily report integration
------------------------
`python -m src.cli kb stats` is called by the daily report, which pastes its
entry count, tag distribution and average confidence into the summary block
so a shrinking or drifting corpus is visible without opening the tree.
"""