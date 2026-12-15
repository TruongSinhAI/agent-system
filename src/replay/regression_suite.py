# Replay: Trace Sampling & Regression Testing

The `agent replay` command group captures real production traces, compiles them into
deterministic regression cases, and re-executes those cases against the current
prompts, tool definitions, and model configuration. It is the primary guard against
silent behavioral regressions introduced by prompt edits, tool schema changes, or
model swaps.

---

## `agent replay generate`

Samples recent successful traces and renders them into regression cases.

```
agent replay generate [options]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--sample <n>` | `20` | Number of traces to sample. |
| `--since <duration>` | `7d` | Only consider traces completed within this window (`30m`, `12h`, `7d`, `2w`). |
| `--out <dir>` | `tests/regression/cases` | Directory for rendered case files. |
| `--status <status>` | `success` | Trace status filter. Repeatable (`success`, `error`, `timeout`). |
| `--tool <name>` | — | Restrict to traces that invoked a given tool. Repeatable. |
| `--strategy <mode>` | `stratified` | `random` \| `stratified` (by entrypoint × tool set) \| `head`. |
| `--dedupe` | on | Collapse traces with identical input slots and tool sequences. |
| `--prune` | off | Delete existing cases not reproduced by the new sample. |
| `--dry-run` | off | Print rendered YAML to stdout; write nothing. |

### Behavior

1. Queries the trace store for traces matching `--since` and `--status`.
2. Selects `--sample` traces using `--strategy`.
3. For each trace extracts:
   - **input slots** — the resolved user/system variables at turn 1
   - **expected tool sequence** — the ordered list of tool invocations, with argument
     matchers for any field flagged as non-deterministic (timestamps, ids, free text)
   - **expected output schema** — the JSON Schema inferred from the final assistant
     message and any structured output block
4. Renders one YAML file per case to `tests/regression/cases/`.

### Example

```
$ agent replay generate --sample 20 --since 7d
sampled 20 of 1,482 traces in window (2025-06-03 → 2025-06-10)
wrote 17 cases to tests/regression/cases/ (3 deduped)
```

`tests/regression/cases/checkout-refund-4f2a.yaml`:

```yaml
id: checkout-refund-4f2a
source:
  trace_id: trc_01HZX8K2M9Q
  captured_at: 2025-06-09T14:22:07Z
  model: claude-sonnet-4-20250514
  prompt_version: prompts/assistant@sha256:9c1e…

input:
  slots:
    customer_id: "cus_8812"
    order_id: "ord_5521"
    reason: "damaged item"
  message: "I got a damaged order, can I get a refund?"

expect:
  tool_sequence:
    - tool: lookup_order
      args:
        order_id: ord_5521
    - tool: check_refund_eligibility
      args:
        order_id: ord_5521
    - tool: issue_refund
      args:
        order_id: ord_5521
        amount: { any: { number: { min: 0 } } }
  output_schema:
    type: object
    required: [refund_id, status, message]
    properties:
      refund_id: { type: string, pattern: "^rf_" }
      status: { type: string, enum: [issued, rejected] }
      message: { type: string, minLength: 1 }

assertions:
  - no_tool_after: final_answer
  - max_turns: 8
```

---

## `agent replay run`

Executes generated cases in a sandbox against the current prompts, tool definitions,
and model configuration, then reports pass/fail per case.

```
agent replay run [options]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--cases <glob>` | `tests/regression/cases/*.yaml` | Case selection. |
| `--sandbox <mode>` | `docker` | `docker` \| `firecracker` \| `mock` (no live model calls). |
| `--parallel <n>` | `4` | Concurrent case executions. |
| `--model <id>` | from `agent.yaml` | Override model under test. |
| `--repeats <n>` | `1` | Repeat each case (used for flake detection). |
| `--max-regressions <pct>` | `10` | Fail the build above this regression rate. |
| `--update-baseline` | off | Rewrite expected values from current output. |
| `--json <path>` | — | Machine-readable report. |
| `--junit <path>` | — | JUnit XML report for CI. |

### Sandbox guarantees

- No network egress except the model endpoint and explicitly allowlisted hosts.
- Tool calls are intercepted: writes are stubbed, reads replay from a frozen fixture
  snapshot recorded at `generate` time.
- Wall-clock and filesystem are namespaced; each case gets a 120s budget.

### Report

```
$ agent replay run --sample 20 --since 7d
running 17 cases against assistant@sha256:9c1e… / gpt-4o-2024-11-20

PASS  checkout-refund-4f2a          1.9s  tools 3/3  schema ok
PASS  order-status-91bc             0.8s  tools 1/1  schema ok
FAIL  address-update-77de           2.4s  tools 2/3  missing: validate_address
FAIL  cancel-subscription-3a01      3.1s  tools 4/4  schema: missing field 'refund_id'
...

15 passed, 2 failed
regressions: 2/17 = 11.8%  (threshold 10%)
BUILD FAILED — regression rate exceeds threshold
```

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | All cases passed, or regression rate ≤ `--max-regressions`. |
| `1` | Regression rate exceeded the threshold. |
| `2` | No cases matched the selector (stale or empty case directory). |
| `3` | Harness error — sandbox unavailable, trace store unreachable, bad config. |
| `4` | Flaky case detected (`--repeats > 1` and results diverge). |

---

## CI integration

Replay runs on **any** change to prompts, tool definitions, or model configuration.

Tracked paths:

```
prompts/**
tools/**
agent.yaml
models/**
```

`.github/workflows/replay.yml`: