agent_type: drift_auditor
schedule:
  cron: "0 3 * * 0"   # Sunday 03:00
  cadence: weekly
description: >
  Weekly drift audit. Samples 30 completed tasks stratified by task_type,
  re-executes each against the current prompt/config, and diffs the result
  against the stored output_signature to detect prompt/config drift.

inputs:
  task_source: tasks.completed
  sample_size: 30
  stratify_by: task_type
  stratification: proportional
  baseline_field: output_signature
  config_ref: config/agent_rules.yaml
  kb_ref: kb/entries

procedure:
  - sample 30 completed tasks stratified by task_type
  - re-execute each task against the current prompt/config
  - diff re-executed output against stored output_signature
  - compute per-task-type drift rate
  - select 5 highest-drift tasks and capture side-by-side diffs
  - emit report
  - scan KB entries for archival candidates

outputs:
  report:
    path: reports/drift-YYYY-WW.md
    format: markdown
    sections:
      - per_task_type_drift_rate
      - top_5_highest_drift_tasks_with_side_by_side_diffs
      - proposed_config_patch
  proposed_patch:
    target: config/agent_rules.yaml
    emit_when: any task_type drift rate > 20%
    condition: drift_rate > 0.20

kb_archival_flags:
  criterion: hit_count == 0
  window_days: 60
  action: flag as archival candidate
  report_section: kb_archival_candidates