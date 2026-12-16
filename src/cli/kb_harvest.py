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
  kb harvest --min-occurrences N --since 7d [--dry-run]
  kb harvest [--since 7d] [--dry-run]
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

`kb harvest [--since 7d] [--dry-run]` is the canonical-pattern harvester. It
scans completed task logs for the requested window (default `7d`), clusters them
by task-type signature -- the tool sequence combined with a hash of the input
schema -- and writes the top-N recurring successful execution traces into the
knowledge base as canonical patterns. Each entry stores:

    * signature (tool sequence + input-schema hash)
    * winning tool sequence
    * avg duration
    * avg token cost
    * 1-3 example payloads

Entries are deduplicated by signature, so re-harvesting the same window is
idempotent and never grows the base with a second copy of a pattern. A diff
summary is emitted to stdout listing the patterns added, the existing patterns
whose aggregates were refreshed, and the duplicates skipped. `--dry-run` prints
that same summary without touching the knowledge base.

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

`kb harvest --min-occurrences N --since 7d` is the end-of-day distiller. It runs
at end-of-day (or from cron) and turns today's completed work into knowledge:

  1. reads the task log and keeps only tasks with status=success in the window
  2. groups them by task type / tool-chain signature
  3. for each group with n >= `--min-occurrences` (default 3) occurrences, emits

        {pattern, tool_sequence, avg_duration_ms, avg_tokens, success_count,
         first_seen, last_seen, example_task_id}

  4. writes the entries to `knowledge/success_patterns.jsonl` and upserts them
     into the vector index so retrieval can match on them immediately
  5. prints a diff of new vs. updated entries (an existing `pattern` is updated
     in place rather than duplicated)

`--dry-run` prints the entries and the diff without touching
`knowledge/success_patterns.jsonl` or the index. This is the only way to
populate a zero-entry knowledge base without waiting for failures to occur.

`kb harvest --promote` marks every entry seen >= 5 times as `canonical`, making
