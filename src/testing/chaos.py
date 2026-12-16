# chaos

Synthetic fault injection for task-trace replay.

## `chaos run --n 20`

Replays the last 20 successful task traces in a sandboxed environment and injects one synthetic fault per trace, then asserts the executor degrades gracefully.

```
chaos run --n 20
```

### Options

| Flag | Default | Description |
| --- | --- | --- |
| `--n <int>` | `20` | Number of recent successful task traces to replay. |
| `--sandbox <dir>` | `.chaos/sandbox` | Isolated replay root; no live credentials, no outbound network. |
| `--out <path>` | `reports/chaos-<date>.json` | Report destination. `<date>` is `YYYY-MM-DD` in local time. |
| `--seed <int>` | derived from trace ids | Deterministic fault placement. |
| `--strict` | off | Exit non-zero if any fault type fails. |

### Faults injected

Exactly one fault is injected per replayed trace, cycled across the four fault types:

1. `tool_timeout` — one tool call exceeds its deadline and is cancelled.
2. `malformed_payload` — one tool call returns a body that fails schema validation.
3. `empty_result_set` — one tool call returns a well-formed empty result set where rows were expected.
4. `permission_revoked` — one permission required by the trace is revoked mid-run.

### Assertions

For each trace the executor must **degrade gracefully**. A run is a pass only if the executor does one of:

- retries the faulted call and completes, or
- falls back to an alternate tool/path and completes, or
- reports a typed error (`ToolTimeout`, `MalformedPayload`, `EmptyResultSet`, `PermissionDenied`) with the fault type named.

A trace **fails** if the executor silently succeeds — i.e. it returns a final result with no retry, no fallback, and no typed error recorded, thereby masking the injected fault.

### Report

Written to `reports/chaos-<date>.json`:

```json
{
  "command": "chaos run --n 20",
  "date": "2025-01-01",
  "traces_replayed": 20,
  "sandbox": ".chaos/sandbox",
  "seed": 1735718400,
  "results": {
    "tool_timeout":        { "injected": 5, "passed": 5, "failed": 0, "status": "pass" },
    "malformed_payload":   { "injected": 5, "passed": 4, "failed": 1, "status": "fail" },
    "empty_result_set":    { "injected": 5, "passed": 5, "failed": 0, "status": "pass" },
    "permission_revoked":  { "injected": 5, "passed": 5, "failed": 0, "status": "pass" }
  },
  "overall": "fail",
  "failures": [
    {
      "trace_id": "trace_0087",
      "fault": "malformed_payload",
      "expected": "retry | fallback | typed_error",
      "observed": "silent_success"
    }
  ]
}
```

`overall` is `pass` only when every fault type has `failed == 0`.