#!/usr/bin/env python3
"""
kb -- knowledge-base CLI.

Commands
--------
  kb harvest [--dry-run] [-n N] [--min-successes K] [--since DAYS]
             [--quality-threshold F] [--quiet] [--install-cron]
  kb harvest [--window 7d] [--min-count 3] [--dry-run] [--promote <slug>]
  kb kb-harvest [--min-occurrences N] [--since 7d] [--dry-run] [--promote]
                [--quiet] [--install-cron]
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

`kb kb-harvest` is the trace miner. It reads every successful task trace under
`data/traces/*.jsonl` (the ~801 traces of the day, or any window given by
`--since`), groups them by

    (task