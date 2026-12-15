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

background_agents:
  RegressionSentinel:
    description: >
      Daily sentinel that reads `src/metrics/history.jsonl`, computes a 7-day
      rolling mean and stddev for `latency`, `token_cost`, and `quality_score`
      per `task_signature`, and compares those against the trailing 30-day
      baseline for the same signature. Any signature whose mean degrades by
      more than 2 stddev, or whose `degraded_rate` rises above 10%, writes a
      finding to `src/reports/regressions.jsonl` with
      {signature, metric, baseline, current, delta_pct, first_seen}.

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