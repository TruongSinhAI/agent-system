#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over `knowledge/base.jsonl`, fed by the
extraction pipeline in `seed_extractor.py` and read by the planner before every
run. Every subcommand reads and writes that same tree and prints its result as
a compact table.

Command groups
--------------
kb list [--type pattern|template|stat] [--min-occurrences N]
    Walk the store in insertion order and print a compact table (id, type,
    occurrences, last access, truncated body). `--type` filters to one entry
    kind -- `pattern` for recurring task shapes, `template` for reusable
    prompt scaffolds, `stat` for measured figures -- and omitting it lists
    every type; `--min-occurrences N` drops entries seen fewer than `N` times,
    which is the knob to reach for when skimming by hand for work that has
    actually repeated.

    kb list --type template --min-occurrences 3

kb show <id>
    Print one entry in full: id, type, timestamp, every tag, the complete body
    with no truncation, the occurrence count, and the access record that
    retrieval scores against (last access, hit count). This is the way to read
    a row from `kb list` without opening `knowledge/base.jsonl` by hand.

    kb show kb-0142

kb stats
    Print a compact summary of the store:

      * entry count, i.e. the total number of rows in `knowledge/base.jsonl`,
      * entries by task_type, i.e. the count of `pattern`, `template` and
        `stat` entries, so an over- or under-populated kind is visible as such,
      * the top-10 most-reused entries, ranked by how many times each has been
        seen or cited,
      * stale entries unused for 30+ days, i.e. every entry whose last access
        is more than thirty days old, which is the first candidate for
        `kb prune`.

    The counts come from the same access records that retrieval scores against,
    so the table describes what the planner actually cited rather than what
    merely exists on disk.

    kb stats

kb search <query>
    Rank the store against a free-text query and return the top-5 entries,
    each printed with its confidence -- the retrieval score that put it in the
    top five -- and its trigger conditions, i.e. the task shapes and tags under
    which the entry should be injected. This is the read path the planner uses
    before a run, exposed so a query can be inspected by hand.

    kb search "rollback after a failed retry"

kb promote <trace_id>
    Manually convert one successful trace into a KB entry, for the cases the
    clustering threshold misses: a trace that worked but only ran once, or one
    whose shape is too specific to have been grouped with anything else. The
    trace's task type, tags and outcome are copied into a new entry in
    `knowledge/base.jsonl`, and the promoted entry is appended beneath a
    `<!-- from KB:<id> -->` marker in the active prompt file under `prompts/`
    so the injected text stays traceable back to the trace it came from.
    Promoting is idempotent: re-running it on the same `trace_id` replaces the
    marked block instead of duplicating it.

    kb promote tr-0937

kb prune --older-than=90d --unused-since=30d
    Archive low-value entries so retrieval precision does not decay as the
    corpus grows. `--older-than=90d` selects entries created more than ninety
    days ago and `--unused-since=30d` selects those whose last access is more
    than thirty days ago; an entry matching both is moved out of
    `knowledge/base.jsonl` into `knowledge/archive.jsonl` rather than deleted,
    so the corpus stays recoverable and the reason can be read back with
    `kb show <id>`.

    kb prune --older-than=90d --unused-since=30d

kb retire <id> --reason <text>
    Mark an entry as retired so retrieval stops surfacing it, and record
    `--reason` alongside the retirement so the decision is legible later.
    Retired entries are kept in the store rather than deleted, so the corpus is
    recoverable and the reason can be read back with `kb show <id>`.

    kb retire kb-0142 --reason "superseded by the retry-before-rollback template"

Planner integration
-------------------
The planner reads the store before each task executes and injects the promoted
templates as a `RELEVANT PRIOR WORK` block placed ahead of the task body,
carrying the `<!-- from KB:<id> -->` markers written by `kb promote`. The entry
IDs that were actually injected are logged to the task's outcome record, so
access recency is measured rather than guessed: those records are what the
stale-entry line of `kb stats` is computed over, what `kb search` scores
against, and what `kb prune` and `kb retire` should be aimed at.

Registration
------------
The `kb` group is registered in the main argparse tree in `src/cli/main.py` via
subparsers, alongside the existing command groups, as `main.kb`, so it is
discoverable with `--help` and reachable as `kb <subcommand>` from the same
top-level parser, with `list`, `show`, `stats`, `search`, `promote`, `prune`,
and `retire` as its verbs. The default output is a human-readable compact
table; `--json` is accepted on every subcommand for scripting.
"""