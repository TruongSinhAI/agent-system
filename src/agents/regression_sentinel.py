```yaml
# Background agent: RegressionSentinel
# Purpose: daily guard against behavioral regressions. Reads
# `src/metrics/history.jsonl`, computes a 7-day rolling mean and stddev for
# `latency`, `token_cost`, and `quality_score` per `task_signature`, and
# compares each against the trailing 30-day baseline for that signature. Any
# signature whose mean degrades by more than 2 stddev, or whose
# `degraded_rate` rises above 10%, writes a finding to
# `src/reports/regressions.jsonl`. Findings are rendered by
# `sentinel report [--since 7d]` in `src/cli/kb.py`.
#
# Golden suite: `sentinel run` executes a fixed 25-task golden suite
# (tests/golden/*.yaml, one per high-frequency task type derived from today's
# volume distribution) on every deploy and every 6 hours, compares results to
# tests/golden/baseline.json using exact-match for deterministic tools and
# semantic similarity > 0.95 for free-text, and on drift opens a diff report at
# reports/sentinel/<timestamp>.md and sets a `regression_risk` flag surfaced on
# the dashboard.

background_agents:
  RegressionSentinel:
    description: >
      Daily sentinel that reads `src/metrics/history.jsonl`, computes a 7-day
      rolling mean and stddev for `latency`, `token_cost`, and `quality_score`
      per `task_signature`, and compares those against the trailing 30-day
      baseline for the same signature. Any signature whose mean degrades by
      more than 2 stddev, or whose `degraded_rate` rises above 10%, writes a
      finding to `src/reports/regressions.jsonl` with
      {signature, metric, baseline, current, delta_pct, first_seen}. The agent
      also exposes `sentinel run`, which executes a fixed 25-task golden suite
      (tests/golden/*.yaml, one per high-frequency task type derived from
      today's volume distribution) on every deploy and every 6 hours, compares
      each result to tests/golden/baseline.json using exact-match for
      deterministic tools and semantic similarity > 0.95 for free-text, and on
      drift opens a diff report at reports/sentinel/<timestamp>.md and sets a
      `regression_risk` flag surfaced on the dashboard.

    enabled: true
    kind: background
    concurrency: 1            # never run two sweeps at once
    timeout: 10m
    retries: 1
    retry_backoff: exponential
    idempotency_key: "regression-sentinel:{{ run.scheduled_for }}"

    schedule:
      type: cron
      cron: "0 6 * * *"       # daily, 06:00 UTC
      timezone: UTC
      jitter: 60s             # spread load across instances
      catch_up: true          # a missed daily sweep is still worth running
      pause_on_failure_threshold: 6   # consecutive failed sweeps pause the agent

    golden_schedule:
      type: cron
      cron: "0 */6 * * *"     # golden suite every 6 hours
      timezone: UTC
      triggers:
        - deploy              # also run on every deploy
      timeout: 15m
      retries: 0              # a drift signal must not be masked by retries
      on_deploy: run          # deploys always execute the golden suite

    runtime:
      target: current_build
      build_ref: "{{ run.git_sha }}"
      data_source: src/metrics/history.jsonl
      read_only: true

    inputs:
      history: src/metrics/history.jsonl
      metrics:
        - latency
        - token_cost
        - quality_score
      group_by: task_signature
      windows:
        current: 7d           # rolling window for mean / stddev
        baseline: 30d         # trailing baseline window
      min_observations:
        current: 5
        baseline: 20
      skip_signatures_below_min: true

    computation:
      rolling:
        mean: rolling_mean
        stddev: rolling_stddev
        span: 7d
      baseline:
        type: trailing
        span: 30d
        store: baselines/regression_30d.json
      degrade_direction:
        latency: higher_is_worse
        token_cost: higher_is_worse
        quality_score: lower_is_worse

    thresholds:
      mean_degradation_stddev: 2       # mean degrades by > 2 stddev
      degraded_rate_max: 0.10          # degraded_rate above 10%
      alert_severity: high
      alert_dedupe_window: 24h

    golden_suite:
      command: sentinel run
      suite_dir: tests/golden
      task_glob: "tests/golden/*.yaml"
      task_count: 25                   # fixed: one per high-frequency task type
      selection:
        source: today_volume_distribution
        strategy: one_per_high_frequency_task_type
        frozen: true                   # suite is fixed; tasks are not sampled per run
      baseline: tests/golden/baseline.json
      comparison:
        deterministic_tools: exact_match
        free_text:
          method: semantic_similarity
          threshold: 0.95              # similarity must exceed 0.95
        drift_on: any_mismatch
      drift:
        report_dir: reports/sentinel
        report_path: reports/sentinel/<timestamp>.md
        report_format: markdown
        report_contents:
          - task_signature
          - expected
          - actual
          - comparison_mode
          - similarity_score
        flag: regression_risk
        flag_scope: dashboard
        flag_clear_on: passing_run

    findings:
      store: src/reports/regressions.jsonl
      format: jsonl
      append: true
      key: [signature, metric]
      upsert: true               # re-detection updates current/delta_pct only
      fields:
        - signature
        - metric
        - baseline
        - current
        - delta_pct
```