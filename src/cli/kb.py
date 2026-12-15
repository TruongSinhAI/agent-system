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

agent kb harvest [--days N] [--min-count M]
    Sweep the recent window for material worth promoting into the store and
    write back whatever it produces. `--days N` bounds the window to the last
    N days of records and `--min-count M` drops any candidate that is not
    supported by at least M independent occurrences, so a single stray
    observation never becomes an entry on its own. The command prints a diff
    of the run -- new entries, updated entries and merged entries, each line
    marked with which of the three it is -- and exits non-zero when the sweep
    produced zero entries, which is how the caller distinguishes "nothing new
    this window" from a successful harvest.

    agent kb harvest --days 7 --min-count 2

agent kb add --tag X --body Y
    Write one entry by hand, bypassing the extraction pipeline. `--tag` may be
    repeated, the body is stored verbatim with no truncation, and the new row
    enters the store as `candidate` with a zero hit count until retrieval
    cites it, so manually added context is held to the same promotion path as
    extracted context rather than being trusted on arrival.

    agent kb add --tag retry --tag rollback --body "Re-run the failed step
    before opening a new task; the retry counter is per-step, not per-task."

agent kb promote <entry_id> --confidence C
    Move one entry up the ladder. `promote` raises a `candidate` to
    `verified` -- or a `verified` entry to standing rule, appending the rule
    text to `prompts/agent_system.md` beneath a provenance comment of the form
    `<!-- from KB:<id> -->` so the injected text stays traceable back to the
    entry it came from. `--confidence 0.95` sets the entry's confidence
    explicitly instead of inheriting the value the harvester or extractor
    computed, which is how an operator pins a rule they have personally
    checked. `demote` does the reverse, dropping an entry to `deprecated` so
    it stops being injected while remaining on disk for audit. Both are
    idempotent: re-running either on the same `id` replaces the marked block
    instead of duplicating it.

    agent kb promote kb-0142 --confidence 0.95
    agent kb demote kb-0088

agent kb stats
    Print a compact summary of the store:

      * entry count, i.e. how many rows the store holds,
      * entry count by tag, i.e. how many rows carry each tag,
      * kind distribution, i.e. the split across entry kinds rather than
        across tags,
      * entry count by status, i.e. the split across `candidate`, `verified`
        and `deprecated`, which is the promotion funnel,
      * average confidence across the store, i.e. the mean of the per-entry
        confidence values,
      * the last-harvest timestamp, i.e. when `kb harvest` last wrote to the
        store,
      * the hit-count leaderboard, i.e. the top-10 entries by `hit_count`,
        ranked by how many times each has been cited,
      * hit rate per entry, i.e. citations over the entries that have ever
        been retrieved, so an entry that is never cited is distinguishable
        from one that is cited often,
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
records are what `hit_count`, `last_used` and the per-entry hit rate are
computed over, what `agent kb search` scores against, what the stale-entry
count in `agent kb stats` is computed from, and what the daily report renders.

Registration
------------
The `kb` group is registered in the main argparse tree in `src/cli/main.py` via
subparsers, alongside the existing command groups, so it is discoverable with
`--help` and reachable from the top-level parser as `agent kb <subcommand>`,
with `search`, `harvest`, `add`, `promote`, `demote` and `stats` as its verbs.
The same registration is mirrored in the click entrypoint so both front doors
expose the group. The default output is a human-readable compact table;
`--json` is accepted on every subcommand for scripting.
"""