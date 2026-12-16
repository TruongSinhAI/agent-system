#!/usr/bin/env python3
"""
kb -- knowledge-base CLI.

Commands
--------
  kb harvest [--dry-run] [-n N] [--min-successes K] [--since DAYS]
             [--quality-threshold F] [--quiet] [--install-cron]
  kb harvest [--window 7d] [--min-count 3] [--dry-run] [--promote <slug>]
  kb harvest [--days 7] [--min-count 3] [--dry-run]
  kb harvest --since 7d --min-occurrences 3 --out knowledge/base.jsonl
             [--dry-run] [--apply]
  kb harvest [--since 7d] [--min-count 3] [--dry-run] [--promote]
  kb stats
  kb promote --intent <id>
  kb kb-harvest [--min-occurrences N] [--since 7d] [--dry-run] [--promote]
                [--quiet] [--install-cron]
  kb kb-harvest [-n N] [--since DAYS] [--min-cluster-size K] [--dry-run]
                [--promote] [--install-cron]
  kb kb-harvest [--since 7d] [--min-hits 3] [--top 20] [--promote] [--diff]
  kb approve <id> [<id> ...]
  kb reject  <id> [<id> ...]
  kb list [--status candidate|live|rejected]
  kb show <id>

`kb harvest` walks the last N completed tasks (default N=200), clusters them by
task-type signature (normalized prompt template + tool sequence), and for every
cluster with >= 3 successes writes a candidate knowledge entry:

    {task_signature, winning_tool_sequence, avg_quality_score, avg_latency,
     example_inputs, example_outputs, created_from: 'auto-harvest'}

Candidates land in `knowledge/candidates.yaml` and stay inert until a human runs
`kb approve <id>`, which promotes them into the live knowledge base
(`knowledge/knowledge.yaml`).

`kb harvest --dry-run` prints the clusters/candidates that would be written and
touches nothing on disk.

`kb harvest --window 7d --min-count 3` is the playbook harvester. It reads
`knowledge/base.jsonl`, clusters entries by embedding similarity of
`normalized_intent`, and for every cluster whose `occurrence_count >= min-count`
emits a draft playbook to `knowledge/playbooks/<slug>.md` containing:

    * the canonical intent (most frequent normalized_intent in the cluster)
    * the tool sequence that succeeded most often
    * median duration
    * median token cost
    * a copy-paste prompt template with {{slots}} inferred from the variable
      substrings shared by the cluster's raw intents

`kb harvest --dry-run` prints those clusters before writing anything.
`kb harvest --promote <slug>` marks `knowledge/playbooks/<slug>.md` active so the
planner injects it into future matching tasks.

`kb harvest --days 7 --min-count 3` is the trace-log harvester. It reads the
run-trace log, clusters successful traces by tool-sequence signature, keeps only
clusters with >= `--min-count` occurrences (default 3), renders each surviving
cluster as a knowledge-base YAML entry, and appends only those entries whose
`pattern` hash is not already present in `knowledge/base.yaml`:

    {pattern, tool_sequence, occurrences, first_seen, last_seen,
     created_from: 'harvest'}

After writing, it prints a diff summary -- new entries appended, existing
entries whose occurrence counts were updated, and duplicates skipped because
their `pattern` hash is already in `knowledge/base.yaml` -- and exits 0.
`--dry-run` prints the same summary without touching `knowledge/base.yaml`.
Wired into the nightly scheduler as `kb harvest --days 1`.

`kb harvest --since 7d --min-occurrences 3 --out knowledge/base.jsonl` is the
self-refilling harvester. It scans the task execution log for the requested
window, keeps only successful runs, and groups them by normalized task
signature -- the embedding of the normalized intent combined with a hash of the
tool-call sequence. Any signature occurring >= `--min-occurrences` times emits a
candidate knowledge entry:

    {signature, tool_sequence, median_latency_ms, median_token_cost,
     occurrence_count, first_seen, last_seen, created_from: 'harvest'}

Candidates are written to `--out` (default `knowledge/base.jsonl`) as JSONL.
`--dry-run` prints the candidates without touching the file; `--apply` appends
them after dedup against existing entry IDs already present in `--out`, so
re-running never duplicates a signature. Wired as a nightly cron job
(`kb harvest --since 7d --min-occurrences 3 --out knowledge/base.jsonl --apply`)
so the KB self-refills.

`kb harvest [--since 7d] [--dry-run] [--min-count 3]` is the success-trace
harvester. It reads successful task traces from the requested window (default
`7d`), groups them by normalized intent plus tool-call sequence, keeps every
group with >= `--min-count` occurrences (default 3), and prints a proposed diff
of the knowledge entries that would change -- new entries to append, existing
entries whose occurrence counts or medians would be updated, and entries skipped
as already present -- before writing anything. `--dry-run` prints that diff and
exits without touching the knowledge base; without it, the surviving entries are
appended to `knowledge/base.jsonl` and the same diff is printed as a record of
what changed.

`kb harvest [--since 7d] [--min-count 3] [--dry-run]` is the task-type
harvester. It scans recent task traces for the requested window (default `7d`),
clusters them by `task_type`, and emits a ranked list of candidate knowledge
entries -- highest occurrence count first -- where each row carries:

    * pattern (the cluster's normalized task-type signature)
    * occurrence count
    * avg duration
    * first_seen / last_seen

Only clusters with >= `--min-count` occurrences (default 3) earn a row.
`--dry-run` prints the proposed entries and stops; without it, every surviving
entry is committed to the KB via `auto_ingest.ingest_success`.

`kb harvest --promote` marks every entry seen >= 5 times as `canonical`, making
it the preferred hit in retrieval ranking for matching tasks.

`kb stats` reports the shape of the current knowledge base: the total entry
count, the top-10 intents by frequency, and the median duration per intent.

    ENTRIES  148
    INTENT                        COUNT  MEDIAN-DUR
    deploy-service                   42        8.3s
    rebuild-index                    31        4.1s
    ...

`kb promote --intent <id>` marks a high-frequency entry as a reusable playbook
and registers it in the task router, so matching intents skip planning entirely
and replay the stored tool sequence directly.

`kb kb-harvest` is the self-filling trace miner. It scans the last N successful
task traces (default N=500, or the window given by `--since`), clusters them by
task-type signature (normalized prompt + tool-call sequence), and writes one
knowledge base entry per cluster containing: task signature, winning tool
sequence, average steps, average latency, and a distilled 2-sentence `playbook`
summary:

    {task_signature, winning_tool_sequence, avg_steps, avg_latency_ms,
     playbook, occurrence_count, created_from: 'kb-harvest'}

`--min-cluster-size 3` (default) sets the smallest cluster that earns an entry,
`--dry-run` prints the entries without touching the KB, and `--promote`
auto-sets entry confidence so the cluster goes live without a human pass. Wired
as a daily cron job (`kb kb-harvest --install-cron`) so the empty KB fills
itself from success data instead of waiting for failures.

`kb kb-harvest --since 7d --min-hits 3 --top 20` is the recurring-pattern
reporter. It scans the task logs for the requested window (default `7d`), groups
runs by normalized intent plus tool-call sequence, and prints a ranked table of
the most recurring patterns -- the `--top N` (default 20) rows by occurrence
count -- with, per row:

    * occurrence count
    * median duration
    * failure rate (failed runs / total runs in the group)