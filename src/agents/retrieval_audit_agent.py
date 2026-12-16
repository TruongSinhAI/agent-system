# Retrieval Feedback Agent

## Purpose
A post-task agent that records whether knowledge-base retrieval actually helped, and turns that signal into a weekly gap report feeding the nightly distiller.

## Trigger
Runs after every completed task, in parallel with task finalization. Never blocks task completion; failures are logged and dropped.

## Emitted Record: `retrieval_event`
One record per task, appended to the retrieval log.

| Field | Type | Notes |
|---|---|---|
| `task_signature` | string | Stable hash of (task type, repo/module, normalized intent). Same signature ⇒ same entry across runs. |
| `kb_query` | string | The exact query string sent to the KB, post-expansion. |
| `entries_returned` | int | Count of entries the KB ranked above threshold. |
| `entries_used` | int | Count of those entries actually cited or incorporated into the output. |
| `was_empty` | bool | True when `entries_returned == 0`. |

Derived at write time: `unused = entries_returned - entries_used`.

## Weekly Job: `kb_gap_report`
Schedule: weekly, Monday 06:00.

1. Aggregate `retrieval_event` over the trailing 7 days, grouped by `task_signature`.
2. Select signatures where `was_empty == true` OR `entries_used == 0` across all their events.
3. Rank by descending event count, tie-break by descending distinct-day count.
4. Emit the top 20 as `kb_gap_report`, each entry carrying: `task_signature`, `event_count`, `days_active`, `sample_queries` (up to 3 representative `kb_query` strings), `total_entries_returned`.

## Routing to the Nightly Distiller
`kb_gap_report` is published to the distiller intake queue with `priority: high`. Each listed signature is treated as a seed candidate: the distiller should attempt to synthesize a new KB entry from the `sample_queries` and the tasks' outputs, rather than waiting for organic coverage.

## Failure Modes
- Duplicate events for one task are deduped on `task_signature` + task id before aggregation.
- If the week yields fewer than 20 qualifying signatures, emit all of them; do not pad.
- If zero events exist for the week, emit an empty report with `event_count: 0` rather than skipping, so the distiller sees the quiet week.