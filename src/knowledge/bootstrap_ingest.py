"""
bootstrap_ingest.py
===================

Seed the empty knowledge base from *successful* task traces rather than waiting
for failures to accumulate.

`mine_success_patterns(task_store, min_support=5)` walks the ~581 daily task
records, groups them by the triple

    (task_type, tool_sequence, prompt_template_hash)

and emits a `playbook` entry for every combination that

  * occurred at least `min_support` times, and
  * succeeded on **100%** of its occurrences.

Each emitted entry carries the canonical parameter set, mean/median duration,
token cost, and the exact argument shapes that worked.  The module is also a
cron worker: `register_cron_job()` installs the nightly `0 3 * * *` schedule and
`run_nightly()` appends the mined playbooks to `knowledge/playbooks.jsonl`,
bumping `confidence` on repeat occurrences and decaying it 5% per unused month.

Bootstrap ingestion
-------------------
`ingest_ledger()` is the one-shot seeder for the currently-empty knowledge base.
It performs a **single pass** over today's 966 ledger tasks, groups them by
`task_type`, drops every cluster that occurs fewer than `--min-occurrences`
times (default 3), and writes one JSON knowledge entry per surviving cluster to
`data/knowledge/*.json`:

    {
      "id":               "kb-<sha1>",
      "key":              "task_type:<task_type>",
      "task_type":        "<canonical task_type>",
      "procedure":        {"tool_sequence": [...], "prompt_skeleton": "..."},
      "cost_profile":     {"median_latency_ms": ..., "median_token_cost": ...},
      "source_task_ids":  [...],
      "confidence":       0.0-1.0,
      "created_at":       "<iso8601 utc>"
    }

The tool sequence is the modal (most common) sequence for the cluster, the cost
figures are medians, and the prompt skeleton is derived from the highest-scoring
run in the cluster with literal values masked out.

Bootstrap playbooks (markdown)
------------------------------
`bootstrap_ingest()` is the companion seeder for the *successful* traces: it
reads today's 358 successful task traces, and for each trace