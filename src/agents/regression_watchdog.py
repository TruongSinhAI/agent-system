```yaml
# agents/watchdog/regression-watchdog.yaml
# Scheduled watchdog agent: daily regression detection over per-task-type metrics.

apiVersion: agents/v1
kind: ScheduledAgent
metadata:
  name: regression-watchdog
  description: >
    Compares today's per-task-type metrics against a trailing 14-day baseline and
    opens an alert on success-rate, latency, or knowledge-ingestion regressions.
  owner: platform-reliability
  tags: [watchdog, regression, metrics, alerts]

schedule:
  cron: "0 2 * * *"          # daily at 02:00
  timezone: UTC
  concurrencyPolicy: Forbid
  catchUp: skip
  timeoutSeconds: 900
  retry:
    maxAttempts: 2
    backoffSeconds: 60

source:
  metrics:
    dataset: metrics.task_type_daily
    granularity: day
    dimensions: [task_type]
    measures:
      - success_rate          # ratio, 0..1
      - p95_latency_ms        # milliseconds
      - knowledge_entries_added   # count per day
  lookback:
    baselineDays: 14          # trailing 14-day baseline window (excludes today)
    excludeCurrentDay: true
    minBaselineDays: 7        # degrade to warn-only if baseline is thinner than this

evaluation:
  scope: per_task_type        # each task_type is evaluated independently
  baseline:
    success_rate: mean
    p95_latency_ms: mean
    knowledge_entries_added: mean
  rules:
    - id: success-rate-drop
      metric: success_rate
      direction: below
      threshold: 0.995        # absolute floor: 99.5%
      label: "success rate below 99.5%"
      severity: critical

    - id: p95-latency-rise
      metric: p95_latency_ms
      direction: above
      threshold: 1.40         # >40% above the 14-day baseline mean
      label: "p95 latency up >40% vs 14-day baseline"
      severity: high

    - id: knowledge-ingestion-drop
      metric: knowledge_entries_added
      direction: below
      thresholdRatio: 0.50    # <50% of the 14-day mean
      label: "knowledge entries/day below 50% of 14-day mean"
      severity: high

  suppress:
    dedupeKey: [rule_id, task_type, date]
    reopenAfterHours: 24
    quietHours: []

actions:
  onAlert:
    - kind: appendLog
      path: alerts/regression.log
      format: jsonl
      fields:
        - timestamp
        - date
        - task_type
        - rule_id
        - severity
        - metric
        - observed
        - baseline
        - delta_pct
        - threshold
      rotate:
        maxBytes: 52428800
        maxFiles: 10

    - kind: dashboardPost
      target: dashboard.regression_summary
      block: |
        ## Regression Watchdog — {{ date }} ({{ time }} UTC)
        Baseline: trailing {{ baselineDays }} days | Scope: per task type

        | Task type | Rule | Observed | Baseline | Δ | Severity |
        |{{ range .alerts }} | {{ .task_type }} | {{ .rule_id }} | {{ .observed }} | {{ .baseline }} | {{ .delta_pct }} | {{ .severity }} |{{ end }}

        Alerts: {{ len .alerts }} | Critical: {{ countCritical .alerts }} | High: {{ countHigh .alerts }}
        Log: alerts/regression.log
      onEmpty:
        post: false           # post nothing when no rule fired

  onNoData:
    - kind: appendLog
      path: alerts/regression.log
      message: "watchdog: no metrics for {{ date }}; baseline comparison skipped"
    - kind: notify
      channel: platform-reliability
      severity: warn

observability:
  emitSpans: true
  counters:
    - watchdog_runs_total
    - watchdog_alerts_total{rule_id,task_type,severity}
    - watchdog_baseline_days
  lastRunState: agents/state/regression-watchdog.json

---
# agents/watchdog/hourly-cost-latency-watchdog.yaml
# Background watchdog agent: hourly p95-latency / token-cost drift detection.

apiVersion: agents/v1
kind: BackgroundAgent
metadata:
  name: hourly-cost-latency-watchdog
  description: >
    Reads the last 24h of data/metrics.jsonl and compares p95 latency and token
    cost per task category against the trailing 7-day baseline. When either
    measure exceeds its baseline by 40% for two consecutive windows, an anomaly
    entry is written to the KB and a line is appended to alerts/regressions.log.
  owner: platform-reliability
  tags: [watchdog, background, latency, token-cost, anomalies]

schedule:
  interval: 1h                # runs hourly
  timezone: UTC
  concurrencyPolicy: Forbid
  catchUp: skip
  timeoutSeconds: 300
  retry:
    maxAttempts: 2
    backoffSeconds: 30

source:
  file: data/metrics.jsonl
  format: jsonl
  window: 24h                 # read the last 24h of records each run
  dimensions: [task_category]
  measures:
    - p95_latency_ms          # milliseconds, 95th percentile per category
    - token_cost              # cost units per category

lookback:
  baselineDays: 7             # trailing 7-day baseline window
  excludeCurrentWindow: true
  minBaselineDays: 3          # degrade to warn-only if baseline is thinner than this

evaluation:
  scope: per_task_category
  baseline:
    p95_latency_ms: mean
    token_cost: mean
  rules:
    - id: p95-latency-drift
      metric: p95_latency_ms
      direction: above
      thresholdRatio: 1.40    # >40% above the 7-day baseline mean
      label: "p95 latency up >40% vs 7-day baseline"
      severity: high

    - id: token-cost-drift
      metric: token_cost
      direction: above
      thresholdRatio: 1.40    # >40% above the 7-day baseline mean
      label: "token cost up >40% vs 7-day baseline"
      severity: high

  persistence:
    consecutiveWindows: 2     # only fire after two hourly windows both breach
    stateKey: [rule_id, task_category]
    resetOnPass: true
  suppress:
    dedupeKey: [rule_id, task_category]
    reopenAfter