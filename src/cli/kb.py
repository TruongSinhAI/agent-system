#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the entry tree in
`knowledge/entries/`, one JSON file per entry, read by the planner before
every run and written by the extraction pipeline as well as by hand. Every
subcommand reads and writes that same tree and prints its result as a
compact table, except `kb query --json` and `kb export --format json`, which
emit JSON so an agent can call them programmatically. The group is registered
in `src/cli/main.py` as a top-level subcommand alongside the existing command
groups and is reachable from it as `python -m src.cli kb ...`; every
subcommand prints its result as a table when stdout is a TTY and as JSON
otherwise, so the same invocation is readable by an operator at a terminal
and parseable by a caller piping the CLI into a tool.

Command groups
--------------
python -m src.cli kb add <type> --signature <sig> --body <text>
    Write one entry by hand for manual curation, bypassing the extraction
    pipeline. `<type>` names the task type the entry belongs to,
    `--signature <sig>` pins the prompt signature the rule was distilled
    from, and `--body <text>` is stored verbatim as the entry body with no
    truncation. `--tag T` may be repeated to attach any number of tags, and
    `--confidence 0-1` pins the entry's confidence explicitly instead of
    inheriting the value the extractor computed. An entry written this way
    enters the store as `candidate` with a zero hit count until retrieval
    cites it, so manually curated context is held to the same promotion path
    as extracted context rather than being trusted on arrival.

    python -m src.cli kb add retry --signature "retry.*failed_step" \
        --body "Re-run the failed step before opening a new task; the retry
        counter is per-step, not per-task." --tag retry --tag rollback \
        --confidence 0.9

python -m src.cli kb query <text> [--top-k 5] [--json]
    Rank the store against a query and return the top-k entries, each with
    its score and its verification status. Ranking is hybrid: a BM25 pass
    over the indexed fields