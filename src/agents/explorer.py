```yaml
# agents/explorer.yaml
# Background 'explorer' agent: proactively re-executes high-frequency task
# templates with perturbed inputs during low-load hours to surface failures
# before users hit them.

name: explorer
kind: background
description: >
  Runs on a schedule and, during low-load hours, re-executes the 5
  highest-frequency task templates from telemetry.jsonl with a perturbed
  input (varied params, edge-case values, empty inputs) to proactively
  surface failures.

schedule:
  cron: "0 3 * * *"
  timezone: UTC
  concurrency: 1
  timeout_seconds: 3600
  max_retries: 1

# Only run the probe when the system is idle; otherwise skip and reschedule.
low_load_window:
  enabled: true
  max_cpu_percent: 40
  max_queue_depth: 3
  on_not_low_load: skip_and_retry
  retry_after_minutes: 30

inputs:
  telemetry: data/telemetry.jsonl
  templates: data/knowledge/templates/

selection:
  strategy: top_by_frequency
  count: 5
  min_occurrences: 3
  window_days: 30
  exclude:
    - deprecated
    - disabled

perturbation:
  # Each selected template is re-executed with one perturbed input per run.
  strategies:
    - varied_params        # substitute plausible alternate values
    - edge_case_values     # boundaries, extremes, unicode, very long strings
    - empty_inputs         # empty string, empty list, null, missing optional keys
  runs_per_template: 3
  seed: telemetry-derived  # deterministic per (template_id, strategy)
  preserve_schema: true

outputs:
  results: data/knowledge/probe_results.jsonl
  append: true
  result_schema:
    - run_id
    - template_id
    - perturbation_strategy
    - input
    - baseline_run_id
    - status              # success | failure | error
    - duration_ms
    - started_at
    - finished_at

failures:
  on_non_success: spawn
  directory: knowledge/failures/
  file_naming: "{template_id}--{perturbation_strategy}--{run_id}.json"
  entry:
    include_diff_against_baseline: true
    diff_source: baseline_run_id
    fields:
      - run_id
      - template_id
      - perturbation_strategy
      - perturbed_input
      - baseline_output
      - actual_output
      - diff
      - status
      - detected_at
  dedupe:
    key: [template_id, perturbation_strategy]
    window_hours: 24
    on_duplicate: bump_count

teardown:
  retain_results_days: 90
  retain_failure_entries: until_resolved
```