#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the entry tree in
`knowledge/entries/`, one JSON file per entry, read by the planner before
every run and written by the extraction pipeline as well as by hand. Every
subcommand reads and writes that same tree and prints its result as a
compact table, except `kb query --json` and `kb export --format json`, which
emit JSON so an agent can call them programmatically. The group is registered
in the main CLI entrypoint alongside the existing command groups and is
reachable from it as `python -m src.cli kb ...`; every subcommand prints its
result as a table when stdout is a TTY and as JSON otherwise, so the same
invocation is readable by an operator at a terminal and parseable by a caller
piping the CLI into a tool.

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
    retrieved it, which is what an operator scans when deciding what to keep
    in the active set.

python -m src.cli kb harvest [--since 7d]
    Batch-extract patterns from the task log and merge them into
    `knowledge/base.json`, the compiled base the planner loads at run time.
    `--since 7d` bounds the sweep to the last seven days of logged tasks; the
    default window is the same seven days, and a longer window such as `--since
    30d` is what an operator reaches for when backfilling after a gap. Extraction
    is idempotent: a pattern whose signature already exists in the base is
    refreshed rather than duplicated, so its hit count and verification status
    survive a re-harvest, and only genuinely new signatures are appended as
    `candidate`. The command prints the number of tasks scanned, the number of
    patterns added and the number refreshed, then writes the base atomically so
    a run that reads it mid-write still sees a complete file.

    `kb harvest` also runs automatically at the end of each daily batch, after
    the batch's own tasks have been appended to the log, so the base the next
    day's planner reads already contains everything the previous day produced.
    The automatic run uses the default seven-day window and never prompts; a
    failed automatic harvest is logged and does not fail the batch, and the
    next day's run picks the same window up again because the sweep is
    idempotent.

    python -m src.cli kb harvest
    python -m src.cli kb harvest --since 30d

python -m src.cli kb search <query>
    Fuzzy-match a query over pattern bodies, signatures and tags and print the
    top three matches with their success counts, the number of runs in which
    each pattern was retrieved and the run went green. Matching is fuzzy in
    both directions: token stems and near synonyms are matched against the
    signature, and tag matches are folded in with a lower weight so a query
    that names a tag still surfaces the playbooks carrying it. Success counts
    are shown next to each hit because a pattern cited often but rarely
    succeeding is a different signal from one cited rarely and always
    succeeding, and the operator deciding whether to promote needs both.

    python -m src.cli kb search "rollback"
    python -m src.cli kb search "retry budget exhausted"

python -m src.cli kb promote <pattern_id>
    Name a pattern and mark it reusable, moving it out of `candidate` and into
    the reusable set the planner is allowed to inject without further review.
    `<pattern_id>` is the id printed by `kb harvest`, `kb search` or `kb list`.
    Promotion records who promoted it and when, and is reversible by marking the
    same id back to `candidate`; it does not reset the hit count, so a pattern
    promoted early still carries the evidence that earned it promotion.

    python -m src.cli kb promote kb_0142

python -m src.cli kb stats
    Print three blocks: the entry count in the store split by verification
    status, the most-reused patterns ranked by hit count with their success
    counts beside them, and the stale entries -- anything not seen, retrieved
    or refreshed, in 30 days. The stale block is the one an operator acts