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

kb promote <id> --to prompts/
    Copy a `template` entry into the active prompt file under `prompts/`,
    appending it beneath a `<!-- from KB:<id> -->` marker so the injected text
    stays traceable back to the entry it came from. Promoting is idempotent:
    re-running it on the same `id` replaces the marked block instead of
    duplicating it. The entry stays in `knowledge/base.jsonl` and remains
    retrievable by `kb list`.

    kb promote kb-0142 --to prompts/

kb retire <id> --reason <text>
    Mark an entry as retired so retrieval stops surfacing it, and record
    `--reason` alongside the retirement so the decision is legible later.
    Retired entries are kept in the store rather than deleted, so the corpus is
    recoverable and the reason can be read back with `kb show <id>`.

    kb retire kb-0142 --reason "superseded by the retry-before-rollback template"

kb stats
    Print a compact summary of the store:

      * entries by type, i.e. the count of `pattern`, `template` and `stat`
        entries, so an over- or under-populated kind is visible as such,
      * the top 10 entries by occurrences, ranked by how many times each has
        been seen or cited,
      * the oldest untouched entry, i.e. the entry whose last access is oldest,
        which is the first candidate for `kb retire`.

    The counts come from the same access records that retrieval scores against,
    so the table describes what the planner actually cited rather than what
    merely exists on disk.

    kb stats

Planner integration
-------------------
The planner reads the store before each task executes and injects the promoted
templates as a `RELEVANT PRIOR WORK` block placed ahead of the task body,
carrying the `<!-- from KB:<id> -->` markers written by `kb promote`. The entry
IDs that were actually injected are logged to the task's outcome record, so
access recency is measured rather than guessed: those records are what the
oldest-untouched-entry line of `kb stats` is computed over and what `kb retire`
should be aimed at.

Registration
------------
The `kb` group is registered in the main argparse tree in `src/cli/main.py` via
subparsers, alongside the existing command groups, as `main.kb`, so it is
discoverable with `--help` and reachable as `kb <subcommand>` from the same
top-level parser, with `list`, `show`, `promote`, `retire`, and `stats` as its
verbs. The default output is a human-readable compact table; `--json` is
accepted on every subcommand for scripting.
"""