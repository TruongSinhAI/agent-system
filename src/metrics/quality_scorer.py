# Post-Task Quality Scoring (0–100 Composite), `scores.jsonl` Persistence & `quality_trend` Report

## 1. Purpose

Success rate is saturated at 100% and no longer discriminates between tasks. A task that reports
`success` may still have produced an unparsable artifact, burned 10× the tokens of its peers, or
been immediately re-prompted by the user. This change adds a **post-task quality scoring layer**
that runs after every task completes and emits a single **0–100 composite score per task**:

```
score = 0.4 * output_validity + 0.3 * efficiency + 0.3 * user_signal
```

Scores are persisted to **`data/metrics/scores.jsonl`**, surfaced through the
**`metrics quality --window 7d`** CLI command, and reported daily as a **`quality_trend`** field.

## 2. Components

All three components are computed on a **0–100** scale; no rescaling is applied at aggregation time.

### 2.1 `output_validity` — weight `0.4`

A schema/parse check against the task class's declared output contract:

| Condition | Score |
| --- | --- |
| Output parses and validates against the declared schema | `100` |
| Output parses but fails one or more field constraints | `50` |
| Output does not parse / fails schema entirely | `0` |

The check is non-blocking: a validity failure never flips the task's `status`.

### 2.2 `efficiency` — weight `0.3`

Tokens and steps are compared against a **task-class baseline** (rolling 30-day median for that
`task_class`), so cheap classes are not penalized against expensive ones:

```
token_ratio = baseline_tokens / max(actual_tokens, 1)
step_ratio  = baseline_steps  / max(actual_steps, 1)
efficiency  = 100 * clamp(0.5 * min(token_ratio, 1) + 0.5 * min(step_ratio, 1), 0, 1)
```

Ratios above `1.0` are clamped, so beating the baseline never scores above `100`. Tasks with no
established baseline for their class fall back to the global baseline and are recorded with
`baseline_source: "global"`.

### 2.3 `user_signal` — weight `0.3`

Explicit signal when available, otherwise implicit:

| Signal | Score | `user_signal_source` |
| --- | --- | --- |
| Explicit thumbs up | `100` | `explicit_up` |
| Explicit thumbs down | `0` | `explicit_down` |
| No re-prompt within `120s` of completion | `100` | `implicit_no_reprompt_120s` |
| Re-prompt within `120s` of completion | `0` | `implicit_reprompt_120s` |
| Task still open at evaluation time / no signal available | `50` | `none` |

The implicit window is configurable via `quality.user_signal_window_seconds` (default `120`).
Implicit scoring is deferred until the window closes; the record is appended to `scores.jsonl` at
that point with `user_signal_source` set accordingly.

## 3. Composite Score

`score` is the weighted sum above, rounded to one decimal place. It is computed once per task run
and is **recomputable** from the raw fields in the persisted record (`tokens_in`, `tokens_out`,
`steps`, `task_class`, `validity`, `user_signal`), which are all retained.

## 4. Persistence — `data/metrics/scores.jsonl`

One JSON object per scored task run, appended:

```json
{"task_id":"t_0192ab","ts":"2025-06-04T18:22:03Z","task_class":"sql_migration","status":"success","tokens_in":1840,"tokens_out":612,"steps":7,"baseline_source":"task_class","output_validity":100.0,"efficiency":72.5,"user_signal":100.0,"user_signal_source":"implicit_no_reprompt_120s","score":91.