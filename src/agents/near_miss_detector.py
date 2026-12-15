# near-miss-scorer

Nightly agent that scores every task completed in the last 24 hours on the dimensions a binary success flag hides, so that tasks which "passed" while degrading are surfaced before they become failures.

## Schedule

- Runs nightly at 02:15 local time.
- Window: tasks with `completed_at` in `[now - 24h, now)`.
- Idempotent per date: re-running on the same day overwrites that day's report and de-duplicates `knowledge/base.jsonl` by `(task_id, date)`.

## Inputs

- Task store: all task records for the window, including `task_id`, `task_type`, `started_at`, `completed_at`, `retries_used`, `token_cost`, `tool_call_count`, `outcome`, `trace`.
- Baselines: trailing 30-day per-`task_type` p50 for `wall_clock`, `token_cost`, `tool_call_count`.
- `knowledge/base.jsonl` for prior findings on the same task_type.

## Scored dimensions

1. `retries_used` — raw count.
2. `wall_clock` — `completed_at - started_at`, compared against p50 `wall_clock` for that `task_type`.
3. `token_cost` — compared against p50 `token_cost` for that `task_type`.
4. `tool_call_count` — compared against p50 `tool_call_count` for that `task_type`.
5. `silent_fallbacks` — count of exceptions swallowed by `try/except` in the task trace, including those that were caught and discarded without a log line, and any fallback path taken (retry with reduced scope, default value substitution, degraded model, cached result used in place of a live call).

## Flagging rule

A metric is flagged when its value is **> 2x the trailing 30-day p50 for that task_type**.

- p50 is computed over the trailing 30 days of completed tasks of the same `task_type`, excluding the current task.
- If a task_type has fewer than 10 prior samples in the window, the p50 is marked `low_confidence` and the 2x rule still applies, but the finding is tagged `low_confidence`.
- `silent_fallbacks` is flagged at any count >= 1 (a swallowed exception is always a near miss, regardless of ratio).
- `retries_used` is flagged at any count >= 1.

## Output

### 1. `reports/near_misses_YYYY-MM-DD.md`

Overwritten each run. Structure:

```
# Near misses — YYYY-MM-DD

Window: <start> → <end>
Tasks scored: N
Flagged: M

## <task_id> — <task_type>
- outcome: <outcome>
- retries_used: <n>            [flagged: yes/no]
- wall_clock: <s>  (p50 <s>, ratio <r>x)   [flagged]
- token_cost: <n> (p50 <n>, ratio <r>x)    [flagged]
- tool_call_count: <n> (p50 <n>, ratio <r>x) [flagged]
- silent_fallbacks: <n>
  - <trace ref>: <exception type> swallowed at <site>
- confidence: normal | low_confidence
```

Flagged tasks are listed first, sorted by highest ratio. Unflagged tasks are omitted from the body and counted in the header only.

### 2. `knowledge/base.jsonl`

One JSON object appended per flagged task:

```json
{"date":"YYYY-MM-DD","task_id":"...","task_type":"...","outcome":"degraded","retries_used":0,"wall_clock_ratio":2.4,"token_cost_ratio":1.1,"tool_call_ratio":0.9,"silent_fallbacks":1,"flagged":["wall_clock","silent_fallbacks"],"confidence":"normal","report":"reports/near_misses_YYYY-MM-DD.md"}
```

`outcome` is always `"degraded"` for these records. Append-only; never rewrite existing lines.

## Failure behavior

- If baselines cannot be computed for a task_type, score the raw dimensions and emit the finding with `confidence: low_confidence` rather than skipping it.
- If the report write fails, still append to `knowledge/base.jsonl` and log the report failure.
- Never mutate the source task records.