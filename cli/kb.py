kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to author, curate, retrieve from and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner and the daily
report. The group is registered as a subparser on the root parser in
cli/main.py, so every verb is reachable as `python -m cli.main kb <verb>`
(and equivalently as `agent kb <verb>`); each verb inherits the shared
`--json` / `--quiet` output flags from the root parser.

CLI surface:

    kb add <key> --content <text> [--tags a,b] [--confidence 0.9]
                                 insert or replace a single curated entry: the
                                 content is embedded with the same encoder used
                                 at write time, the comma-separated --tags list
                                 is normalised and stored for FTS5 keyword
                                 matching, and the supplied --confidence
                                 (default 0.9, validated to the 0.0–1.0 range)
                                 seeds the entry's retrieval weight. Re-adding
                                 an existing key updates content, tags and
                                 confidence in place and re-indexes the entry,
                                 so hit_count and the last-used timestamp
                                 survive the update
    kb search <query> [--top-k 5] [--min-score 0.75]
                                 semantic retrieval over the knowledge base.
                                 The query is embedded with the same encoder
                                 used at write time, scored by cosine
                                 similarity against the persisted entry
                                 vectors, and fused with FTS5 keyword scoring
                                 so that exact key/tag hits are not lost to
                                 embedding drift. Every hit prints its raw
                                 embedding similarity score next to the fused
                                 score, along with its tier, confidence,
                                 hit_count and last-used timestamp, so an
                                 operator can tune the 0.75 retrieval
                                 threshold empirically; hits below --min-score
                                 are dropped and the --top-k (default 5)
                                 highest-scoring matches are printed. --limit
                                 is accepted as a deprecated alias for --top-k
    kb list [--sort hits|confidence|recent] [--limit 20]
                                 browse the live entries without a query: the
                                 result set is ordered by --sort (hit_count
                                 descending, confidence descending, or
                                 last-used descending; default hits) and
                                 truncated to --limit (default 20), printing
                                 each entry's key, tags, confidence, hit_count
                                 and last-used timestamp
    kb promote <id> --confidence <float>
                                 raise trust in a proven entry: the stored
                                 confidence is overwritten with the supplied
                                 value (validated to the 0.0–1.0 range), the
                                 curated flag is set so the distiller will not
                                 re-derive it, the entry's retrieval weight is
                                 recomputed from the new confidence, and the
                                 entry is re-indexed in the shared
                                 FTS5/embedding index
    kb retire <id>
                                 soft-delete a single entry: it is moved to the
                                 `archived` tier and excluded from planner
                                 injection and retrieval, but its row, vector
                                 and FTS5 record are retained so it stays
                                 exportable and can be restored. Retiring an
                                 already-archived entry is a no-op
    kb stats
                                 print knowledge-base health: total entry count
                                 (live vs archived), the top-10 entries by
                                 hit_count, every entry with zero hits (the
                                 long tail that has never earned a retrieval),
                                 and the stale entries untouched for more than
                                 90 days, each with confidence and last-used
                                 timestamp