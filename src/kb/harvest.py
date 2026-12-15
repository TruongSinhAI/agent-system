schedulers/nightly.yaml:

jobs:
  - name: kb-harvest
    description: >
      Mine the last N successful task traces and distill them into
      knowledge base entries. Reads logs/traces/*.jsonl, groups by
      task_type signature, extracts (input_shape -> action_sequence ->
      verified_outcome), scores candidates by frequency and recency,
      deduplicates against existing knowledge/entries via embedding
      cosine similarity > 0.88, and writes surviving candidates as
      knowledge/entries/<slug>.md with frontmatter
      {task_type, trigger_conditions, winning_sequence, avg_latency_ms,
      avg_tokens, confidence, source_trace_ids, created_at}.
      Emits a summary to reports/kb-harvest-<date>.md.
    schedule: "15 3 * * *"
    timezone: UTC
    command: kb harvest --lookback-days=30 --min-occurrences=2 --max-entries=25
    args:
      traces_glob: logs/traces/*.jsonl
      entries_dir: knowledge/entries
      report_dir: reports
      report_name: "kb-harvest-<date>.md"
      group_by: task_type_signature
      extract:
        input_shape: true
        action_sequence: true
        verified_outcome: true
      scoring:
        frequency_weight: 0.6
        recency_weight: 0.4
        recency_half_life_days: 14
      dedupe:
        method: embedding_cosine
        threshold: 0.88
        corpus: knowledge/entries
      limits:
        max_entries: 25
        min_occurrences: 2
      frontmatter:
        - task_type
        - trigger_conditions
        - winning_sequence
        - avg_latency_ms
        - avg_tokens
        - confidence
        - source_trace_ids
        - created_at
    dry_run: false
    timeout_minutes: 20
    retries: 1
    on_failure: notify
    notify:
      - channel: ops
        template: kb-harvest-failed

  - name: kb-harvest-dry-run
    description: >
      Weekly rehearsal of kb harvest that writes no entries and only
      produces the report, used to validate scoring and dedupe
      thresholds before promotion.
    schedule: "45 3 * * 0"
    timezone: UTC
    command: kb harvest --lookback-days=30 --max-entries=25 --dry-run
    dry_run: true
    timeout_minutes: 20
    retries: 0
    on_failure: notify
    notify:
      - channel: ops
        template: kb-harvest-failed