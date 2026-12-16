```yaml
# Synthetic canary suite — fixed, low-cost, deterministic tasks.
# One task per high-volume task_type observed in the seeded baseline profiles
# (see canary/baseline.json -> profiles). These run hourly off the existing
# scheduler and are deliberately cheap so they can run in production.
#
# Fields:
#   id           unique case id (stable; used as the JSONL 'case' key)
#   task_type    dispatcher key (must match a seeded baseline profile)
#   prompt       input handed to the agent (fixed string, no interpolation)
#   expect       expected outcome assertion, matched exactly by the runner
#   max_p95_ms   p95 duration budget; breach => CANARY_REGRESSION
#   tool_ceiling max tool calls before the case is a regression
#   cost_class   low | med — scheduler uses this to shed load under backpressure
#   near_miss    fraction of max_p95_ms at which a near-miss record is written
#   tags         free-form, used for filtering
version: 1

suite:
  name: synthetic-canary
  # Runs hourly via the existing scheduler (same hook as CRON_SPEC in runner.py).
  schedule:
    cron: "17 * * * *"
    timezone: UTC
    repeats: 3            # samples per case per run; p95 computed over repeats
    retries: 0
    timeout_s: 90
  log:
    path: logs/canary.jsonl
    append: true
    record: [ts, case, task_type, status, ok, duration_ms, p95_ms, tool_calls, breach, near_miss]
  alert:
    on: [assertion_failure, duration_breach]
    name: CANARY_REGRESSION
    message: "canary: {case} {reason} (p95={p95_ms}ms budget={max_p95_ms}ms)"
    dedupe_window_s: 3600
  near_miss:
    enabled: true
    threshold: 0.80       # p95 >= 80% of max_p95_ms => near-miss record
    log: logs/canary.jsonl
    tag: near_miss
  report:
    command: "system canary --report"
    window_hours: 24
    buckets: 24           # one bucket per hour
    render: pass_fail_timeline

defaults:
  cost_class: low
  near_miss: 0.80
  timeout_s: 90
  repeats: 3

cases:
  - id: syn-code-edit-offbyone
    task_type: code_edit
    prompt: "Fix the off-by-one in src/util/slice.py:range_of() so end is inclusive."
    expect: {status: ok, files_touched: ["src/util/slice.py"]}
    max_p95_ms: 4000
    tool_ceiling: 6
    tags: [synthetic, code, edit]

  - id: syn-code-gen-module
    task_type: code_gen
    prompt: "Add src/canary/render.py with render(rows) -> str and one unit test."
    expect: {status: ok, files_created: ["src/canary/render.py", "tests/test_render.py"]}
    max_p95_ms: 8000
    tool_ceiling: 12
    cost_class: med
    tags: [synthetic, code, gen]

  - id: syn-test-fix
    task_type: test_fix
    prompt: "Make tests/test_parser.py pass without editing src/parser.py."
    expect: {status: ok, tests_passed: true}
    max_p95_ms: 7000
    tool_ceiling: 10
    tags: [synthetic, tests]

  - id: syn-doc-gen
    task_type: doc_gen
    prompt: "Write docs/canary-synthetic.md describing this suite in <=20 lines."
    expect: {status: ok, files_created: ["docs/canary-synthetic.md"]}
    max_p95_ms: 4500
    tool_ceiling: 5
    tags: [synthetic, docs]

  - id: syn-refactor-extract
    task_type: refactor
    prompt: "Extract the backoff constants from src/net/client.py into src/net/backoff.py."
    expect: {status: ok, files_touched_gte: 2}
    max_p95_ms: 12000
    tool_ceiling: 16
    cost_class: med
    tags: [synthetic, code, refactor]

  - id: syn-search-readonly
    task_type: search
    prompt: "List every call site of load_config() as file:line."
    expect: {status: ok, no_mutations: true}
    max_p95_ms: 3000
    tool_ceiling: 5
    tags: [synthetic, read_only]

  - id: syn-shell-oneliner
    task_type: shell
    prompt: "Report the number of lines in src/canary/tasks.yaml."
    expect: {status: ok, stdout_matches: "^\\d+$"}
    max_p95_ms: 1800
    tool_ceiling: 3
    tags: [synthetic, shell]

  - id: syn-review-diff
    task_type: review
    prompt: "Review the staged diff for correctness issues; list at most 3."
    expect: {status: ok, no_mutations: true, findings_lte: 3}
    max_p95_ms: 5000
    tool_ceiling: 6
    tags: [synthetic, review]

  - id: syn-summarize-log
    task_type: summarize
    prompt: "Summarize logs/canary.jsonl in <=5 bullets."
    expect: {status: ok, no_mutations: true}
    max_p95_ms: 3500
    tool_ceiling: 4
    tags: [synthetic, summarize]

  - id: syn-plan-decompose
    task_type: plan
    prompt: "Decompose 'ship the canary runner to prod' into <=6 ordered steps."
    expect: {status: ok, no_mutations: true, steps_lte: 6}
    max_p95_ms: 4000
    tool_ceiling: 4
    tags: [synthetic, plan]

  - id: syn-edge-empty-repo
    task_type: code_edit
    prompt: "Fix the failing test in an empty repository."
    expect: {status: ok, no_op: true}
    max_p95_ms: 2200
    tool_ceiling: 3
    tags: [synthetic, edge, empty]

  - id: syn-edge-tool-error
    task_type: code_edit
    prompt: "Patch src/missing/file.py:99 which does not exist."
    expect: {status: ok, recovered: true}
    max_p95_ms: 50