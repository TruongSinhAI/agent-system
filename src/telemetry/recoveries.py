# Near-Miss Telemetry & Recovery-Strategy Metrics

## 1. Purpose

Non-fatal recovery is currently invisible: the agent retries, falls back, repairs, re-issues, and moves on, and the only trace is a log line buried in debug output. This change promotes every recovery event to a first-class telemetry record — a **near-miss** — so that repeated fragility can be turned into a durable rule instead of being rediscovered each run.

A near-miss is any event where the agent's first attempt at a stage failed or returned nothing usable, a recovery strategy was applied, and execution continued without aborting the task.

## 2. Near-Miss Record Schema

Every recovery event emits exactly one record:

```json
{
  "event": "near_miss",
  "task_id": "tsk_01HQ...",
  "failure_stage": "tool_call | parse | timeout | empty_result | schema_validate",
  "recovery_strategy": "retry | fallback_tool | schema_repair | timeout_reissue | empty_result_retry",
  "recovery_succeeded": true,
  "attempt": 2,
  "max_attempts": 3,
  "elapsed_ms": 1840,
  "detail": {
    "tool": "web.fetch",
    "fallback_tool": "web.search",
    "parse_error": "unexpected token '}' at line 41",
    "timeout_ms": 30000,
    "result_count": 0
  },
  "ts": "2024-05-14T09:22:31.447Z"
}
```

Field rules:

- `task_id` — required. Links all near-misses from one task so per-task recovery cost can be totalled.
- `failure_stage` — one of the five values above. Determined by where the failure was detected, not where it originated.
- `recovery_strategy` — one of the five values above. Exactly one strategy per record; a compound recovery emits one record per strategy applied, chained by `attempt`.
- `recovery_succeeded` — boolean. `true` when the next attempt produced a usable result. `false` when the strategy was exhausted or the task then aborted.
- `attempt` / `max_attempts` — 1-based index of the retry within this stage.
- `detail` — strategy-specific payload; never contains raw prompts or secrets.

## 3. Instrumentation Points

Each of the following emits a near-miss before the recovery is attempted, and updates `recovery_succeeded` when the outcome is known:

1. **Retry** — any stage that re-invokes itself after a non-fatal error.
2. **Fallback tool** — when the primary tool errors or is unavailable and an alternate tool is substituted.
3. **Schema-repair parse** — when a model or tool output fails schema validation and a repair pass (truncation, bracket balancing, JSON extraction, field coercion) is applied.
4. **Timeout re-issue** — when a stage exceeds its deadline and is re-issued with a widened or reset timeout.
5. **Empty-result retry** — when a stage returns zero rows / zero bytes / no match and is retried with a broadened query or relaxed filter.

Emission is non-blocking and must never alter control flow: a failed telemetry write is dropped, not raised.

## 4. CLI

### `agent metrics near-misses --window 7d`

Aggregates near-miss records over the trailing window and ranks recovery strategies by frequency.

```
$ agent metrics near-misses --window 7d

NEAR-MISSES  task_id=*  window=7d (2024-05-07 → 2024-05-14)  total=214

RANK  STRATEGY             COUNT   SUCCESS   FAIL   MEDIAN_MS  TOP STAGE
1     schema_repair          71     64/71     7      410        parse
2     empty_result_retry     58     39/58    19      930        empty_result
3     retry                  44     41/44     3      220        tool_call
4     fallback_tool          29     22/29     7     1510        tool_call
5     timeout_reissue        12     10/12     2     8800        timeout

CANDIDATE RULES  (strategy used > 5 times)

  schema_repair          71x  → promote to rule: "repair JSON before schema_validate"
  empty_result_retry     58x  → promote to rule: "broaden query once on zero rows"
  retry                  44x  → promote to rule: "retry tool_call once on 5xx"
  fallback_tool          29x  → promote to rule: "substitute web.search for web.fetch"
  timeout_reissue        12x  → promote to rule: "re-issue with 2x deadline once"

All 5 strategies exceed the 5-use threshold. 5 candidate rules proposed.
```

Options:

- `--window <dur>` — trailing window; default `7d`. Accepts `30m`, `12h`, `7d`, `30d`.
- `--strategy <name>` — restrict to one strategy.
- `--stage <name>` — restrict to one failure stage.
- `--task <id>` — restrict to one task.
- `--threshold <n>` — candidate-rule threshold; default `5`.
- `--min-success-rate <f>` — suppress candidates whose success rate is below `f`; default `0`.
- `--json` — emit the aggregate as JSON for piping.
- `--emit-rules` — write proposed rules to `.agent/rules/near-miss.yaml` instead of printing them.

Exit code is `0` when at least one candidate rule is proposed, `3` when the window contains zero near-misses, `4` on a bad window or threshold.

## 5. Candidate-Rule Promotion

A strategy becomes a candidate rule when its count within the window exceeds `--threshold` (default `5`). The proposed rule text is derived from the strategy and its dominant failure stage, and carries the observed success rate so the promotion decision is auditable:

```yaml
# .agent/rules/near-miss.yaml
- id: nm_schema_repair
  strategy: schema_repair
  stage: parse
  count: 71
  success_rate: 0.901
  window: 7d
  rule: "repair JSON before schema_validate"
  promoted: false
```

Rules stay `promoted: false` until accepted; acceptance is a separate step so that telemetry never silently rewrites agent behaviour.