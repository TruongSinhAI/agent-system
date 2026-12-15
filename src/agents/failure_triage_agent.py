# Triage Agent

## Trigger

Activates **only** when `failures > 0`. Current failure count: `0` → agent remains **IDLE** (loaded, armed, no action taken). Re-evaluates on every new failure event.

## Inputs

- `failure_id` — unique failure identifier
- `task_signature` — normalized hash of task type + tool chain + target
- `trace` — full execution trace (all spans, args, stdout/stderr, exit codes)
- `kb_index` — pointer to `knowledge/failures.jsonl`

## Pipeline (per failure)

1. **Fetch full trace.** Pull the complete trace, not the summary. Truncate only at span boundaries, never mid-record.
2. **Classify cause** into the fixed taxonomy (exactly one primary class, optional secondary):

   | Class | Signal |
   |---|---|
   | `tool_error` | tool raised / non-zero exit / exception |
   | `timeout` | deadline exceeded, no response within budget |
   | `bad_args` | schema mismatch, missing/invalid parameter |
   | `permission` | authz/authn denial, 403, missing scope |
   | `rate_limit` | 429, backpressure, quota exhausted |
   | `model_output` | malformed/unparseable/empty generation |
   | `prompt_gap` | correct output shape, wrong intent/instructions |
   | `unknown` | none of the above match |

3. **Search KB** for prior entries with the same `task_signature`. Record `prior_count` and `prior_ids`.
4. **Emit one-line diagnosis** + suggested fix, routed by class:

   | Class | Route |
   |---|---|
   | `tool_error`, `timeout`, `bad_args` | `code_fix` |
   | `model_output`, `prompt_gap` | `prompt_tweak` |
   | `permission`, `rate_limit` | `rule_update` |
   | `unknown` | `code_fix` (default, flagged `low_confidence: true`) |

5. **Append** the triaged failure to `knowledge/failures.jsonl` (one JSON object per line, append-only).
6. **Auto-create KB entry** when the same class recurs **3+ times** (i.e. `prior_count >= 2` and this is the 3rd), writing a consolidated entry with the shared `task_signature`, dominant class, and the fix that succeeded most often.

## Diagnosis line format

```
[<failure_id>] <class> | <task_signature> | <one-line cause> | fix→<route>: <suggested fix> | prior=<n>
```

## KB record schema (`knowledge/failures.jsonl`)

```json
{
  "failure_id": "f-000123",
  "ts": "2024-01-01T00:00:00Z",
  "task_signature": "sig:ab12cd34",
  "class": "tool_error",
  "secondary_class": null,
  "cause": "http tool returned 500 on retry 3",
  "route": "code_fix",
  "suggested_fix": "add backoff + retry cap in http tool wrapper",
  "prior_count": 0,
  "kb_entry_created": false,
  "low_confidence": false
}
```

## State

- `status`: `idle` (failures == 0) | `active` (failures > 0)
- `failures_seen`: 0
- `kb_path`: `knowledge/failures.jsonl`
- `recurrence_threshold`: 3