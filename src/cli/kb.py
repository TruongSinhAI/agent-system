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
    Rank the store against a query with BM25 over the indexed fields, then
    optionally rerank the shortlist with the embedding model when
    `--rerank` is passed, and return the top-k entries -- each with its score
    and its verification status (`candidate`, `verified`, `deprecated`) -- so
    the caller can see not only how strongly an entry matched but how much
    trust it carries. Matching is fuzzy rather than exact: stems, word order
    and near synonyms all count, which is what makes the read path usable
    before a run when the query is a paraphrase of the stored entry.

    agent kb search "rollback after a failed retry" --rerank -k 5

agent kb add --tag X --body Y
    Write one entry by hand, bypassing the extraction pipeline. `--tag` may be
    repeated, the body is stored verbatim with no truncation, and the new row
    enters the store as `candidate` with a zero hit count until retrieval
    cites it, so manually added context is held to the same promotion path as
    extracted context rather than being trusted on arrival.

    agent kb add --tag retry --tag rollback --body "Re-run the failed step
    before opening a new task; the retry counter is per-step, not per-task."

agent kb promote <id> / agent kb demote <id>
    Move one entry between the three statuses. `promote` raises a `candidate`
    to `verified` -- or a `verified` entry to standing rule, appending the rule
    text to `prompts/agent_system.md` beneath a provenance comment of the form
    `<!-- from KB:<id> -->` so the injected text stays traceable back to the
    entry it came from. `demote` does the reverse, dropping an entry to
    `deprecated` so it stops being injected while remaining on disk for
    audit. Both are idempotent: re-running either on the same `id` replaces the
    marked block instead of duplicating it.

    agent kb promote kb-0142
    agent kb demote kb-0088

agent kb stats
    Print a compact summary of the store:

      * entry count by tag, i.e. how many rows carry each tag,
      * entry count by status, i.e. the split across `candidate`, `verified`
        and `deprecated`, which is the promotion funnel,
      * the hit-count leaderboard, i.e. the top-10 entries by `hit_count`,
        ranked by how many times each has been cited,
      * the stale-entry count, i.e. the number of entries whose `last_used` is
        older than the staleness window, so unused context is visible rather
        than silently accumulating.

    The rates come from the same access records that retrieval scores against,
    so the table describes what the planner actually cited rather than what
    merely exists on disk.

    agent kb stats

Daily report integration
------------------------
`agent kb stats` is called by the daily report, and its output is rendered
alongside the task counts for the same window: entries added, the current
status split, and the stale-entry count appear next to tasks run and tasks
succeeded, so KB growth is visible in the same place as throughput rather than
in a separate command an operator has to remember to run.

Planner integration
-------------------
The planner reads the store before each task executes and injects matching
entries as a `RELEVANT PRIOR WORK` block placed ahead of the task body,
carrying the `<!-- from KB:<id> -->` markers written by `agent kb promote`.
Only `verified` entries are injected; `candidate` entries are eligible for
search results but not for injection, and `deprecated` entries are excluded
from both. The entry IDs that were actually injected are logged to the task's
outcome record, so access recency is measured rather than guessed: those
records are what `hit_count` and `last_used` are computed over, what
`agent kb search` scores against, what the stale-entry count in
`agent kb stats` is computed from, and what the daily report renders.

Registration
------------
The `kb` group is registered in the main argparse tree in `src/cli/main.py` via
subparsers, alongside the existing command groups, so it is discoverable with
`--help` and reachable from the top-level parser as `agent kb <subcommand>`,
with `search`, `add`, `promote`, `demote` and `stats` as its verbs. The default
output is a human-readable compact table; `--json` is accepted on every
subcommand for scripting.
"""