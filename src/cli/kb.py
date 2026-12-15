#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the entry tree in
`knowledge/entries/`, one JSON file per entry, read by the planner before
every run and written by the extraction pipeline as well as by hand. Every
subcommand reads and writes that same tree and prints its result as a
compact table, except `kb query --json` and `kb export --format json`, which
emit JSON so an agent can call them programmatically. The group is reachable
from the main entrypoint as `python -m src.cli kb ...`.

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

python -m src.cli kb list [--min-uses N] [--sort used_count]
    List the entries the store already holds, most-reused first. `--min-uses
    N` drops anything cited fewer than N times so the table shows only
    playbooks that have actually paid for themselves, and `--sort used_count`
    is the ordering that surfaces them, ranked by hit count rather than by
    creation date or confidence. Each row carries the entry id, its tag set,
    its verification status and the number of runs that retrieved it, which
    is what an operator scans when deciding what to promote by hand.

    python -m src.cli kb list --min-uses 3 --sort used_count

python -m src.cli kb promote <task_id>...
    Manually turn one successful run into a canonical entry. `<task_id>` names
    a run in the run log; the command lifts that run's plan, its step
    outcomes and the commands it actually executed into a single entry marked
    `canonical`, which is the status retrieval treats as settled rather than
    `candidate`. The entry inherits the run's tags and its confidence is set
    from the run's own success, so a promoted rule starts trusted instead of
    waiting to accumulate hits.

    The argument accepts the last N task IDs from the run log, so an operator
    can seed the empty KB in one pass today rather than waiting for organic
    accumulation: pass the N ids explicitly, or let the command take the tail
    of the log when none are given. Promoting an id that is already canonical
    is a no-op that reports the existing entry, so re-running the same seed
    batch is safe.

    python -m src.cli kb promote 8f2c1a
    python -m src.cli kb promote 8f2c1a 91b0d4 c3e7aa   # seed three runs
    python -m src.cli kb promote                        # last N from the log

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

python -m src.cli kb prune [--older-than 90d] [--min-confidence 0.4]
                       [--stale-days 30] [--min-uses 2]
    Drop entries that have stopped earning their place. `--older-than 90d`
    bounds the sweep to entries whose last use is older than the given window
    and `--min-confidence 0.4` spares anything the store still trusts, so an
    old but well-supported rule survives while an unused, low-confidence one
    is removed. `--stale-days 30` is the same window expressed in days for
    callers that count in days rather than durations, and `--min-uses 2`
    adds a second condition: an entry never retrieved, or retrieved fewer
    than twice, is stale regardless of age, and decaying confidence past the
    threshold is removed even when the entry is still being cited. The two
    windows compose, so a sweep can be bounded by age, by usage, or by both.
    Pruned entries are moved aside rather than deleted, and the command
    prints how many it removed per tag so the operator can see what the
    sweep cost.

    python -m src.cli kb prune --older-than 90d --min-confidence 0.4
    python -m src.cli kb prune --stale-days 30 --min-uses 2

python -m src.cli kb export [--format json|markdown]
    Write the whole store out for human review. `--format json` emits the
    entries as a JSON array of `{id, status, tags, confidence, uses,
    created, body}` objects, the same shape `kb query --json` uses per row,
    so a review can be diffed or fed back in. `--format markdown` emits one
    table row per entry grouped by tag, which is the form that reads well in
    a pull request or a wiki page when a person is auditing what the planner
    is allowed to cite. Export never mutates the tree.

    python -m src.cli kb export --format json > kb-snapshot.json
    python -m src.cli kb export --format markdown > kb-review.md

Wiring
------
The group is registered on the main CLI parser alongside the other command
groups, so it is invoked as `python -m src.cli kb <subcommand> ...` and is
also reachable as `agent kb <subcommand> ...` from the packaged entrypoint.
`kb query --