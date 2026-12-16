```yaml
# agents/retro.yaml
name: retro
description: >
  Nightly retrospective agent. Reads the task timeline and the knowledge base,
  clusters task signatures, and emits a dated insight report plus proposed rules
  for human approval.

schedule:
  cron: "0 2 * * *"          # nightly, 02:00 local
  timezone: local
  on_missed_run: skip        # do not backfill more than one run

inputs:
  - path: metrics/timeline.csv
    format: csv
    required: true
    columns: [ts, task_id, signature, duration_s, status, actor]
  - path: knowledge/base.jsonl
    format: jsonl
    required: true
    fields: [id, kind, signature, text, created_at, provenance]

outputs:
  report:
    path: knowledge/insights/{{ now | date("YYYY-MM-DD") }}.md
    format: markdown
    overwrite: false
    create_dirs: true
  proposals:
    path: config/rules.proposals.yaml
    format: yaml
    mode: append            # never rewrite existing approved rules
    max_entries: 5

parameters:
  cluster:
    algorithm: signature-hash + minhash-merge
    similarity_threshold: 0.82
    min_cluster_size: 3
  repeat_window_days: 14
  week_over_week:
    current_window_days: 7
    baseline_window_days: 7
    duration_metric: mean
    alert_threshold_pct: 25
  max_patterns: 3
  max_proposals: 5

steps:
  - id: load
    do: read inputs
  - id: cluster
    do: >
      Group timeline rows by signature; merge signatures whose similarity
      exceeds the threshold; drop clusters smaller than min_cluster_size.
  - id: rank_patterns
    do: >
      Score each cluster by occurrence count within repeat_window_days,
      weighted by total duration saved when the cluster is expressible as a
      macro. Emit the top max_patterns.
  - id: detect_regressions
    do: >
      For every signature present in both the current and baseline windows,
      compute mean duration; flag any whose mean rose by more than
      alert_threshold_pct week-over-week, with absolute and relative deltas.
  - id: propose_rules
    do: >
      Derive up to max_proposals new rules from the ranked patterns and
      flagged regressions; render each as a YAML snippet and append to the
      proposals file under a dated key.
  - id: emit
    do: write report, then append proposals

report_template: |
  # Retro {{ now | date("YYYY-MM-DD") }}

  ## 1. Repeated task patterns worth promoting to macros
  {{#each top_patterns}}
  - **{{signature}}** — {{count}} occurrences in {{repeat_window_days}}d,
    {{total_duration_s}}s total. Proposed macro: `{{macro_name}}`.
  {{/each}}

  ## 2. Duration regressions (>25% week-over-week)
  {{#each regressions}}
  - **{{signature}}** — mean {{prev_mean_s}}s → {{mean_s}}s
    (+{{delta_pct}}%)
  {{/each}}
  {{#unless regressions}}_None._{{/unless}}

  ## 3. Proposed new rules (awaiting human approval)
  {{#each proposals}}
  ```yaml
  {{snippet}}
  ```
  {{/each}}

proposal_snippet_template: |
  - id: rule-{{ date("YYYYMMDD") }}-{{ n }}
    status: proposed
    signature: "{{ signature }}"
    rationale: "{{ rationale }}"
    rule: |
      {{ rule_body }}

failure_policy:
  on_missing_input: abort_and_notify
  on_partial_window: annotate report with "insufficient baseline"
  notify: [ops-channel]
```