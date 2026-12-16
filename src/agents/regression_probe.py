```yaml
# agents/probe.yaml
# Probe agent: runs a YAML-defined suite of known-good tasks against the live
# runtime, asserts output schema + latency budget per task, and records
# pass/fail results to data/probes/<timestamp>.json.

apiVersion: agents/v1
kind: AgentType
metadata:
  name: probe
  description: >
    Regression probe. Executes a suite of known-good tasks (seeded from the top
    10 most-frequent task signatures in the metrics log), asserts the expected
    output schema and a per-task latency budget, and writes pass/fail results
    to data/probes/<timestamp>.json. Supports --diff to compare against the
    previous run and report newly failing or newly slow tasks.
  owner: platform-reliability
  version: 1.0.0

spec:
  entrypoint: bin/probe
  runtime: node20
  timeoutSeconds: 900
  concurrency: 1

  cli:
    usage: "probe run --suite <path> --on schedule [--diff]"
    flags:
      - name: suite
        type: path
        required: true
        description: Path to the probe suite YAML file.
      - name: on
        type: enum
        values: [schedule, manual, ci]
        required: true
        description: Trigger source. `schedule` is used by the daily job below.
      - name: diff
        type: boolean
        default: false
        description: >
          Compare this run against the most recent prior run in data/probes/
          and report newly failing or newly slow tasks.
      - name: out
        type: path
        default: data/probes/
        description: Directory for result artifacts.

  suite:
    seed:
      source: metrics-log
      path: data/metrics/tasks.jsonl
      strategy: top_n_signatures
      n: 10
      signature: "{tool}|{intent}|{args_shape}"
      window: 30d
      minCount: 20
      write: suites/known-good.yaml   # seeded suite is committed to the repo
    tasks:
      - id: seed-01
        signature: "search|web_lookup|{query}"
        input: { query: "quarterly revenue filings" }
        expect:
          schema: schemas/search_result.v1.json
          minItems: 1
          latencyBudgetMs: 4000
      - id: seed-02
        signature: "fs|read_file|{path}"
        input: { path: fixtures/README.md }
        expect:
          schema: schemas/text_blob.v1.json
          latencyBudgetMs: 800
      - id: seed-03
        signature: "llm|summarize|{text_len}"
        input: { text: fixtures/sample.txt, maxTokens: 256 }
        expect:
          schema: schemas/summary.v1.json
          latencyBudgetMs: 12000
      # seeds 04-10 are appended by the seeder from the metrics log

  assertions:
    schema:
      mode: strict
      onMismatch: fail
    latency:
      mode: budget
      onExceed: slow          # recorded as pass=false, reason=latency
      slowFactor: 1.0

  results:
    dir: data/probes/
    filename: "{timestamp}.json"   # e.g. 2025-06-02T03-15-00Z.json
    format: json
    retention: 90d
    fields: [runId, timestamp, suite, trigger, tasks, summary, diff]

  diff:
    baseline: previous-run        # newest file in data/probes/ older than this run
    report:
      newlyFailing: tasks[].id where prev=pass and now=fail
      newlySlow: tasks[].id where prev.latencyMs < budget and now.latencyMs >= budget
      recovered: tasks[].id where prev=fail and now=pass
    exitCode:
      newlyFailing: 1
      newlySlowOnly: 0
      clean: 0

  schedule:
    - name: probe-daily
      cron: "15 3 * * *"
      timezone: UTC
      args: ["run", "--suite", "suites/known-good.yaml", "--on", "schedule", "--diff"]
      onFail: notify#platform-reliability
      retry: { attempts: 2, backoffSeconds: 60 }
```