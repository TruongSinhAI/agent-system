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

python -m src.cli kb list [--tag X] [--limit N] [--min-uses N]
                       [--sort used_count]
    List the entries the store already holds, most-reused first. `--tag X`
    narrows the table to entries carrying that tag, so an operator auditing
    one playbook family does not have to scan the whole corpus, and
    `--limit N` caps the rows printed, which is what keeps the table readable
    on a large store. `--min-uses N` drops anything cited fewer than N times
    so the table shows only playbooks that have actually paid for themselves,
    and `--sort used_count` is the ordering that surfaces them, ranked by hit
    count rather than by creation date or confidence. Each row carries the
    entry id, its tag set, its verification status and the number of runs that
    retrieved it, which is what an operator scans when deciding what to
    promote by hand.

    python -m src.cli kb list --tag retry --limit 20
    python -m src.cli kb list --min-uses 3 --sort used_count

python -m src.cli kb show <id>
    Print one entry in full: its id, verification status, tag set,
    confidence, hit count, creation and last-use timestamps, and the complete
    body with no truncation. `kb list` and `kb search` show only a preview of
    the body, so this is the command to reach for when a row looks relevant
    and the operator needs the whole rule before deciding whether to promote,
    edit or prune it. An unknown id is reported as a miss rather than as an
    empty entry, so a typo in the id is distinguishable from an entry that
    exists but has an empty body.

    python -m src.cli kb show 8f2c1a

python -m src.cli kb search <query>
    Rank the store against a query using BM25 over the tags and the pattern
    text of each entry, and print the top matches with their scores. Unlike
    `kb query`, which reranks a BM25 shortlist by embedding similarity when
    the model is available, `kb search` is lexical only and dependency-free,
    so it returns the same ordering with or without the embedding model
    loaded and is the form the planner uses before a run. The result is a
    table of `{id, score, tags, preview}` rows; `--top-k` bounds it and
    defaults to 3, which is what the planner asks for.

    python -m src.cli kb search "rollback after a failed retry"
    python -m src.cli kb search "retry budget" --top-k 5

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
      * tag distribution, i.e. how many entries carry each tag