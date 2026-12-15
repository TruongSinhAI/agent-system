kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to retrieve from, curate, prune and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner and the daily
report. The group is registered as a subparser on the root parser in
cli/main.py, so every verb is reachable as `python -m cli.main kb <verb>`
(and equivalently as `agent kb <verb>`); each verb inherits the shared
`--json` / `--quiet` output flags from the root parser.

CLI surface:

    kb search <query> [--top-k 5] [--min-confidence 0.5]
                                 semantic retrieval over the auto-recorded
                                 task signatures. The query is embedded with
                                 the same encoder used at write time, scored
                                 by cosine similarity against the persisted
                                 entry vectors, and fused with FTS5 keyword
                                 scoring so that exact key/tag hits are not
                                 lost to embedding drift. Results below
                                 --min-confidence (default 0.5) are dropped,
                                 and the --top-k (default 5) highest-scoring
                                 matches are printed with each entry's tier,
                                 confidence, hit_count and last-used
                                 timestamp. --limit is accepted as a
                                 deprecated alias for --top-k
    kb promote <entry_id> --confidence 0.9 [--tier <tier>]
                                 manually certify a single entry: the stored
                                 confidence is overwritten with the supplied
                                 value (validated to the 0.0–1.0 range), the
                                 curated flag is set so the distiller will not
                                 re-derive it, the entry's retrieval weight is
                                 recomputed from the new confidence, and the
                                 entry is re-indexed in the shared
                                 FTS5/embedding index. With --dry-run the
                                 proposed diff (old confidence, new
                                 confidence, retrieval-weight change) is
                                 printed and nothing is written
    kb prune --stale-days 30 --min-hits 1
                                 archive entries that are no longer earning
                                 their place: an entry is a candidate when it
                                 has been untouched for more than --stale-days
                                 (default 30) AND its hit_count is below
                                 --min-hits (default 1), i.e. zero retrievals
                                 in the window. Candidates are moved to the
                                 `archived` tier rather than deleted, so they
                                 drop out of planner injection and retrieval
                                 but remain exportable. canonical entries are
                                 always exempt. Prints the count archived and
                                 the entry ids; --dry-run prints the candidate
                                 list without writing
    kb stats
                                 print knowledge-base health: total entry count
                                 (live vs archived), the hit_count distribution
                                 bucketed as 0 / 1–4 / 5–19 / 20+ so the
                                 long-tail of never-retrieved entries is
                                 visible, average confidence across live
                                 entries (and the mean of the top decile for
                                 comparison), and the top-10 most-retrieved
                                 entries with hit counts, confidence and
                                 last-used timestamps