# Triage Agent

## Trigger

Runs on **any** failure raised in the task runner's exception path. Current failure count: `0` → agent remains **IDLE** (loaded, armed, no action taken). Every exception, non-zero exit, or unhandled rejection is routed through `triage` before the runner unwinds.

## Inputs

- `failure_id` — unique failure identifier
- `task_signature` — normalized hash of task type + tool chain + target
- `trace` — full execution trace (all spans, args, stdout/stderr, exit codes)
- `exception` — the raised error object (type, message, stack, cause chain)
- `kb_index` — pointer to `failures/log.jsonl`

## Pipeline (per failure)

1. **Fetch full trace.** Pull the complete trace, not the summary. Truncate only at span boundaries, never mid-record. Attach the exception type and top frames as `root_cause_evidence`.
2. **Classify** into the fixed taxonomy (exactly one class, or `null` when no signal matches):

   | Class | Signal |
   |---|---|
   | `prompt_overflow` | context/token budget exceeded, truncated prompt, `context_length_exceeded` |
   | `tool_timeout` | deadline exceeded, no response within budget, socket/HTTP timeout |
   | `schema_mismatch` | schema validation failure, missing/invalid/extra parameter, type coercion error |
   | `permission_denied` | authz/authn denial, 401/403, missing scope or credential |
   | `rate_limit` | 429, backpressure, quota exhausted, throttling header present |
   | `null_output` | empty/unparseable generation, null or zero-length tool result |
   | `dependency_error` | missing/incompatible package, unresolved import, version conflict |
   | `null` | none of the above match (unclassified, flagged `low_confidence: true`) |

3. **Search KB** for prior entries with the same `task_signature`. Record `prior_count` and `prior_ids`.
4. **Emit a typed diagnosis** and persist it:

   ```json
   {
     "failure_id": "f-000123",
     "ts": "2024-01-01T00:00:00Z",
     "task_signature": "sig:ab12cd34",
     "failure_class": "tool_timeout",
     "root_cause_evidence": "http tool span exceeded 30000ms budget; stderr: 'connect timeout after 3 retries'",
     "suggested_fix": "raise http timeout to 60s and cap retries at 2 with jitter",
     "auto_retryable": true,
     "retry_strategy": { "backoff_ms": 2000, "max_attempts": 3 }
   }
   ```

   Retry policy per class:

   | Class | `auto_retryable` | `retry_strategy` |
   |---|---|---|
   | `tool_timeout` | `true` | `{backoff_ms: 2000, max_attempts: 3}` |
   | `rate_limit` | `true` | `{backoff_ms: 5000, max_attempts: 5}` (honor `Retry-After` when present) |
   | `null_output` | `true` | `{backoff_ms: 1000, max_attempts: 2}` |
   | `dependency_error` | `true` | `{backoff_ms: 3000, max_attempts: 2}` |
   | `prompt_overflow` | `false` | `{backoff_ms: 0, max_attempts: 0}` |
   | `schema_mismatch` | `false` | `{backoff_ms: 0, max_attempts: 0}` |
   | `permission_denied` | `false` | `{backoff_ms: 0, max_attempts: 0}` |
   | `null` | `false` | `{backoff_ms: 0, max_attempts: 0}` |

5. **Append** the typed diagnosis to `failures/log.jsonl` (one JSON object per line, append-only). The `failure_class` field is always present so the log can be grouped without re-parsing.
6. **Auto-create KB entry** when the same class recurs **3+ times** (i.e. `prior_count >= 2` and this is the 3rd), writing a consolidated entry with the shared `task_signature`, dominant class, and the fix that succeeded most often.

## Wiring into the task runner

The runner's exception path is the single entry point:

```python
try:
    result = run_task(task)
except Exception as exc:
    diagnosis = triage(exc, trace=collector.dump(), task_signature=signature(task))
    log_jsonl("failures/log.jsonl", diagnosis)          # class always recorded
    if diagnosis["auto_retryable"]:
        result = retry(task, diagnosis["retry_strategy"])
    raise
```

No failure may bypass this path; a raised exception that is not triaged is treated as a runner defect.

## Diagnosis line format

```
[<failure_id>] <failure_class> | <task_signature> | <root_cause_evidence> | fix: <suggested_fix> | retry=<backoff_ms>ms x<max_attempts> | prior=<n>
```

## CLI

```
triage summary --group-by class
```

Groups `failures/log.jsonl` by `failure_class` and prints counts descending, surfacing the dominant failure mode:

```
class              count  pct   dominant_fix
tool_timeout         41   38%   raise http timeout to 60s, cap retries at 2
schema_mismatch      27   25%   tighten tool arg schema, reject extra keys
rate_limit           19   18%   honor Retry-After, backoff 5s x5
null_output          11   10%   regenerate with non-empty constraint
prompt_overflow       6    6%   trim context window before dispatch
dependency_error      4    4%   pin transitive dep versions
```

## State

- `status`: `idle` (failures == 0) | `active` (failures > 0)
- `failures_seen`: 0
- `kb_path`: `failures/log.jsonl`
- `recurrence_threshold`: 3
- `group_by`: `class`