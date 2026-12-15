#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over `knowledge/base.jsonl`, read by
the planner before every run and written by the extraction pipeline in
`seed_extractor.py`. Every subcommand reads and writes that same tree and
prints its result as a compact table. The group is reachable from the main
entrypoint as `agent kb ...`.

Command groups
--------------
agent kb search <query>
    Fuzzy-match the intent text of a query against the store and print the top
    5 entries, each with its `hit_count` -- how many times it has been cited --
    and its `last_used` timestamp, so recency and reuse are visible side by
    side. Matching is fuzzy rather than exact: stems, word order and near
    synonyms all count, which is what makes the read path usable before a run
    when the query is a paraphrase of the stored entry.

    agent kb search "rollback after a failed retry"

agent kb show <id>
    Print one entry in full: id, type, timestamp, every tag, the complete body
    with no truncation, the occurrence count, the access record that retrieval
    scores against (last access, hit count), and the evidence task IDs -- the
    traces the entry was derived from or last cited by -- so a row from
    `agent kb search` can be traced back to the work that produced it without
    opening `knowledge/base.jsonl` by hand.

    agent kb show kb-0142

agent kb promote <id> --rule
    Convert one procedural entry into a permanent rule. `--rule` marks the
    entry as standing instruction rather than retrieved context, and the rule
    text is appended to `prompts/agent_system.md` beneath a provenance comment
    of the form `<!-- from KB:<id> -->`, so the injected text stays traceable
    back to the entry it came from. Promoting is idempotent: re-running it on
    the same `id` replaces the marked block instead of duplicating it.

    agent kb promote kb-0142 --rule

agent kb stats
    Print a compact summary of the store:

      * entry count, i.e. the total number of rows in `knowledge/base.jsonl`,
      * the top-10 entries by `hit_count`, ranked by how many times each has
        been cited,
      * the kb_miss rate over the last 7 days, i.e. the share of lookups in
        that window that returned no entry above the retrieval threshold,
      * average tool-calls-per-task before vs. after KB adoption, i.e. the
        mean tool-call count over tasks run before the store was populated and
        over those run after it, which is the figure the store is judged on.

    The rates come from the same access records that retrieval scores against,
    so the table describes what the planner actually cited rather than what
    merely exists on disk.

    agent kb stats

Planner integration
-------------------
The planner reads the store before each task executes and injects matching
entries as a `RELEVANT PRIOR WORK` block placed ahead of the task body,
carrying the `<!-- from KB:<id> -->` markers written by `agent kb promote
--rule`. The entry IDs that were actually injected are logged to the task's
outcome record, so access recency is measured rather than guessed: those
records are what `hit_count` and `last_used` are computed over, what
`agent kb search` scores against, and what the kb_miss rate and the
tool-calls-per-task comparison in `agent kb stats` are computed from.

Registration
------------
The `kb` group is registered in the main argparse tree in `src/cli/main.py` via
subparsers, alongside the existing command groups, so it is discoverable with
`--help` and reachable from the top-level parser as `agent kb <subcommand>`,
with `search`, `show`, `promote` and `stats` as its verbs. The default output
is a human-readable compact table; `--json` is accepted on every subcommand
for scripting.
"""