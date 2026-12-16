```yaml
# agents/retro.yaml
name: retro
description: >
  Weekly retrospective agent. Reads the last 7 days of run logs and knowledge
  entries, compares them against the prior week, and emits a dated weekly
  report plus machine-readable signals for downstream consumption.

schedule:
  cron: "0 23 * * 0"          # weekly, Sunday 23:00 local
  timezone: local
  on_missed_run: skip         # do not backfill more than one run

inputs:
  - path: logs/runs/*.jsonl
    format: jsonl
    required: true
    window_days: 7
    fields: [ts, task_id, signature, duration_s, status, actor, tools]
  - path: knowledge/base.jsonl
    format: jsonl
    required: true
    fields: [id, kind, signature, text, created_at, provenance]

outputs:
  report:
    path: docs/retros/{{ now | date("YYYY-WW") }}.md
    format: markdown
    overwrite: false
    create_dirs: true
  signals:
    path: src/knowledge/signals.jsonl
    format: jsonl
    mode: append              # never rewrite prior weeks' signals
    schema: signals.v1

parameters:
  window_days: 7
  baseline_window_days: 7
  volume_metric: run_count
  duration_metric: total
  alert_threshold_pct: 25
  top_signatures: 5
  uncovered_min_occurrences: 3
  repeat_run_threshold: 2      # ">2x in a row" => at least 3 consecutive
  max_playbook_stubs: 5

steps:
  - id: load
    do: >
      Read the last window_days of run logs and all knowledge entries;
      also load the immediately preceding baseline_window_days of run logs
      for comparison.
  - id: trend
    do: >
      Compute run volume and total duration for the current and baseline
      windows; report absolute and relative deltas and flag any metric that
      moved by more than alert_threshold_pct.
  - id: rank_signatures
    do: >
      Aggregate duration_s per signature over the current window and emit the
      top top_signatures by total time spent as automation candidates.
  - id: find_uncovered
    do: >
      For every signature occurring at least uncovered_min_occurrences times
      with no matching knowledge entry, emit a draft playbook stub.
  - id: find_composite_gaps
    do: >
      Scan each run's ordered tools list for a tool repeated more than
      repeat_run_threshold times consecutively; emit one candidate per such
      run as a missing composite tool.
  - id: emit
    do: >
      Write the report, then append one signals record per finding to
      src/knowledge/signals.jsonl.

report_template: |
  # Retro {{ now | date("YYYY-WW") }}

  Window: {{ window_start }} → {{ window_end }} ({{ window_days }}d)
  Baseline: {{ baseline_start }} → {{ baseline_end }} ({{ baseline_window_days }}d)

  ## 1. Volume and duration trend vs prior week
  - Runs: {{ current_runs }} vs {{ prev_runs }} ({{ runs_delta_pct }}%)
  - Total duration: {{ current_duration_s }}s vs {{ prev_duration_s }}s
    ({{ duration_delta_pct }}%)
  {{#if trend_alerts}}
  _Alerts:_ {{ trend_alerts }}
  {{/if}}

  ## 2. Top {{ top_signatures }} signatures by total time spent (automation candidates)
  {{#each top_signatures}}
  - **{{ signature }}** — {{ total_duration_s }}s across {{ count }} runs
    ({{ share_pct }}% of window).
  {{/each}}
  {{#unless top_signatures}}_None._{{/unless}}

  ## 3. Signatures seen ≥{{ uncovered_min_occurrences }}× with no knowledge entry (draft playbook stubs)
  {{#each uncovered}}
  - **{{ signature }}** — {{ count }} occurrences, no knowledge entry.
    Draft stub: `playbooks/drafts/{{ slug }}.md`
  {{/each}}
  {{#unless uncovered}}_None._{{/unless}}

  ## 4. Repeated tool invocations suggesting a missing composite tool
  {{#each composite_gaps}}
  - **{{ tool }}** ×{{ run_count }} in a row (run {{ run_id }}) — candidate
    composite: `{{ composite_name }}`
  {{/each}}
  {{#unless composite_gaps}}_None._{{/unless}}

signals_schema: |
  {"week":"YYYY-WW","kind":"trend|automation_candidate|playbook_stub|composite_gap",
   "signature":str|null,"metric":{...},"provenance":str}

failure_policy:
  on_missing_input: abort_and_notify
  on_partial_window: annotate report with "insufficient baseline"
  notify: [ops-channel]

# ---------------------------------------------------------------------------
# Nightly retro agent
# ---------------------------------------------------------------------------
nightly:
  name: retro-nightly
  description: >
    Nightly retrospective agent. Reads the last 24h of telemetry/quality.jsonl
    and task logs, clusters them by task_type, and emits a dated daily report
    plus a ranked proposal queue for human approval.
  schedule:
    cron: "0 2 * * *"          # nightly, 02:00 local
    timezone: local
    on_missed_run: skip        # do not backfill more than one run

  inputs:
    - path: telemetry/quality.jsonl
      format: jsonl
      required: true
      window_hours: 24
      fields: [ts, task_id, task_type, score, status, retries, tool_errors,
               fallback_used, duration_s, model, actor]
    - path: logs/runs/*.jsonl
      format: jsonl
      required: true
      window_hours: 24
      fields: [ts, task_id, task_type, signature, tools, status, retries,
               duration_s]

  cluster_by: task_type

  outputs