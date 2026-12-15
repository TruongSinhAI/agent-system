# Knowledge Extraction Pass

Runs automatically at the end of every task batch, and nightly via cron as a catch-up sweep.

## Trigger

- **Batch hook:** invoked as the final step of a task batch, after all tasks in the batch reach a terminal state.
- **Cron:** `17 3 * * *` — nightly sweep over any completed tasks not yet extracted (covers batches that crashed before the hook fired).

## Scope

Only tasks in a `completed` state are eligible. Failed, cancelled, and in-flight tasks are skipped.

## Extraction

For every completed task, build a structured record:

| Field | Source |
|---|---|
| `task_signature` | normalized intent + hash of the tool sequence |
| `inputs` | resolved task parameters, normalized |
| `tool_call_sequence` | ordered list of tool invocations |
| `durations` | per-step and total wall-clock |
| `output_artifacts` | paths/URIs produced |
| `tags` | derived from intent classification and tool set |

`task_signature` is computed from the normalized intent string concatenated with a hash of the canonicalized tool call sequence, so cosmetic differences in argument ordering or whitespace do not split a signature.

## Deduplication

Deduplicate on `task_signature`. On collision, merge rather than append: increment `hit_count`, refresh `last_used`, and keep the most recent `procedure_steps[]` and `output_artifacts` while preserving any `gotchas[]` not already recorded.

## Storage

Write to `knowledge/entries/*.json`, one file per signature, filename derived from the signature hash.

```json
{
  "id": "kb_7f3a91c",
  "signature": "sig_7f3a91c",
  "summary": "string",
  "procedure_steps": ["string"],
  "tools": ["string"],
  "gotchas": ["string"],
  "created_at": "2024-01-01T00:00:00Z",
  "hit_count": 0,
  "last_used": "2024-01-01T00:00:00Z"
}
```

## Seed

The knowledge base is currently empty. Back-fill it from the last 7 days of the 1158 successful runs, grouping by `task_signature` and emitting one entry per distinct signature.

## Cap

After seeding, retain only the top 200 signatures by frequency (`hit_count`, descending). Drop the remainder so the KB starts dense rather than noisy. Ties at the 200th position are broken by most recent `last_used`.