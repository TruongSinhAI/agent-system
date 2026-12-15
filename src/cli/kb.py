#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over `knowledge/base.jsonl`, fed by the
extraction pipeline in `seed_extractor.py` and read by the planner before every
run. Every subcommand reads and writes that same tree and prints its result as
a compact table.

Command groups
--------------
kb list --limit N
    Walk the store in insertion order and print the first `N` entries as a
    compact table (id, timestamp, tags, truncated body). `--limit` caps the
    table; omitting it prints the whole store, which is only sane for small
    bases, so it is the knob to reach for when skimming by hand.

    kb list --limit 20

kb search "<query>" --k 5
    Hybrid retrieval over `knowledge/base.jsonl`. Each entry is scored twice and
    the two scores are fused: a BM25 pass over the entry's title, body and tags
    for lexical matches, and a vector cosine pass over the entry embedding when
    an embedding backend is configured (BM25 alone otherwise, so the same
    invocation works offline and online). `--k` caps the result table at the
    top `k` matches (default 5); each row carries the entry id, the fused score,
    which of the two passes contributed it, and a snippet around the best
    matching span, so every hit is traceable back to its provenance id.

    kb search "how do we handle a failed migration" --k 5

kb show <entry_id>
    Print one entry in full: id, timestamp, every tag, the complete body with no
    truncation, and the access record that retrieval scores against (last
    access, hit count). This is the way to read a hit from `kb list` or
    `kb search` without opening `knowledge/base.jsonl` by hand.

    kb show kb-0142

kb add --text "<text>" --tags <tag,...>
    Append a new entry to `knowledge/base.jsonl`, assigning it a fresh entry id
    and stamping it with the current timestamp. `--text` is the entry body and
    `--tags` is a comma-separated tag list; the tags are indexed by both
    retrieval passes, so the entry is reachable by `kb search` immediately and
    counted by `kb stats` under its top tags.

    kb add --text "retry a failed migration before rolling back" --tags migration,safety

kb promote <entry_id> --to-playbook
    Lift a single entry into `playbooks/learned_playbooks.md` so that it is
    injected into every task's system prompt as an always-on instruction rather
    than being retrieved on demand. `--to-playbook` names the playbook block the
    entry is appended under; promoting is idempotent, so re-running it on the
    same `entry_id` refreshes the block instead of duplicating it. The entry
    stays in `knowledge/base.jsonl` and remains retrievable by `kb search`.

    kb promote kb-0142 --to-playbook migration-safety

kb seed --from-logs <path> --min-frequency 2
    Bulk-promote recurring work into the store. `--from-logs PATH` points at a
    tree of task logs; the logs are scanned, every task statement is reduced to
    a TF-IDF vector, and the tasks are clustered by prompt similarity with a
    cosine threshold of 0.75, so paraphrases of the same task land in one
    cluster. Any cluster that appears >=2 times -- `--min-frequency 2` sets that
    floor -- is promoted into a first-class knowledge entry rendered from the
    canonical template (task type, the steps that worked, the tags, and the
    representative prompts), with a fresh entry id and the timestamp of the
    earliest contributing run so growth-rate and staleness accounting stay
    honest. Clusters below the floor are reported as one-offs and left out.
    Entries already present -- matched on the cluster's canonical signature --
    are skipped, which makes seeding re-runnable over the same logs without
    duplicating the corpus.

    kb seed --from-logs runs/ --min-frequency 2

kb prune --older-than 90d --unused
    Drop entries that have stopped earning their place. `--older-than 90d`
    selects entries whose last access is older than the given window (the
    duration is `90d`, `4w`, or a bare day count); `--unused` additionally
    restricts the sweep to entries that have never been cited by a retrieval.
    Pruned entries are moved to `knowledge/pruned.jsonl` rather than deleted, so
    the store is recoverable, and the command prints how many entries it retired
    per tag.

    kb prune --older-than 90d --unused

kb stats
    Print a compact summary of the store:

      * entry count,
      * coverage %, i.e. the share of logged tasks that matched at least one
        store entry at retrieval time, so a store that is large but never cited
        is visible as such,
      * growth rate, i.e. entries added per day over the observed window,
      * the top 10 task types, ranked by how many entries and retrievals fall
        under each,
      * the top 10 most reused entries, ranked by how many retrievals cited
        each one,
      * the top 10 recurring tags, ranked by how often each tag appears across
        the store,
      * the stalest entries by `last_accessed`, i.e. the entries whose last
        access is oldest, with the 30-day stale-entry count alongside.

    The counts come from the same access records that retrieval scores against,
    so the table describes what the planner actually cited rather than what
    merely exists on disk.

    kb stats

kb export --format json|md > KNOWLEDGE.md
    Render the whole store as one document. `--format md` emits a Markdown file
    with one section per entry, headed by the entry id and its tags, so the file
    can be checked in and read without the CLI; `--format json` emits the raw
    entries as a JSON array for machine consumption. Redirect the stdout to
    write it.

    kb export --format md > KNOWLEDGE.md

Planner integration
-------------------
`kb search` is wired into the planner: before each task executes, the task
statement is searched with `--k 5` and the top-3 retrieved entries are injected
into the system prompt as a `RELEVANT PRIOR WORK` block placed ahead of the task
body, followed by the always-on playbooks promoted with `kb promote
--to-playbook`. The entry IDs that were actually injected are logged to the
task's outcome record, so access recency is measured rather than guessed: those
records are what `kb stats` counts as stale past the 30-day window, what its
coverage %, most-reused ranking and stalest-by-`last_accessed` list are computed
over, and what `kb prune --older-than 90d --unused` sweeps.

Registration
------------
The `kb` group is registered in the main argparse/click tree in
`src/cli/main.py` alongside the existing command groups, as `main.kb`, so it is
reachable as `kb <subcommand>` from the same top-level parser, with `list`,
`search`, `show`, `add`, `promote`, `seed`, `prune`, `stats`, and `export` as
its verbs. The default output is a human-readable compact table; `--json` is
accepted on every subcommand for scripting.
"""