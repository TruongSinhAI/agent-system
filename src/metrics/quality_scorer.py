# Quality Scoring: `score_task`, `metrics/quality.jsonl`, and `quality report`

## 1. Purpose

Success rate is saturated at 100% and carries no signal. A task that reports `success` may still have
retried three times, burned ten times the median token budget for its task type, taken four times the
median wall clock, or leaned on the knowledge base far more than its peers. The binary
success/failure flag is therefore **kept unchanged** — it remains the gate — and a **per-task Quality
Score in 0–100** is computed alongside it, independent of that flag, from four equally weighted
components:

- **retries_used** (weight 25) — lower is better; 0 retries scores full marks
- **tokens_consumed vs `task_type` median** (weight 25) — lower is better
- **wall_clock vs `task_type` median** (weight 25) — lower is better
- **knowledge_hits_used** (weight 25) — lower is better

Scores are produced by `score_task(trace)`, appended by the task completion hook to
`metrics/quality.jsonl`, and aggregated by the `quality report` CLI, which prints p50/p90 per task
type and flags any type whose p90 has risen more than 20% week-over-week as `drifting`.

> This section supersedes the earlier five-component composite (correctness / efficiency / autonomy /
> artifact completeness / confidence), the `metrics/quality_scores` table, and the
> `output_non_empty` / `schema_valid` / `latency_within_p95` / `no_retries` / `no_user_edit` blend.
> Those are not implemented; the schema below replaces them.

## 2. `score_task`

`score_task` is a single-pass, side-effect-free function. It never mutates the trace, never raises on
malformed input, and never changes a run's `success` verdict — the quality score is an observability
signal, not a gate.

```python
WEIGHTS = {
    "retries_used":         25,
    "tokens_consumed":      25,
    "wall_clock":           25,
    "knowledge_hits_used":  25,
}

RETRY_DECAY = 0.5          # 0 retries -> 1.0, 1 -> 0.5, 2 -> 0.25, 3 -> 0.125
RATIO_FLOOR = 0.20         # component floor; a 5x median cost still scores 0.20

def _ratio_component(value: float, median: float) -> float:
    """1.0 at or below the median, decaying toward RATIO_FLOOR as the ratio grows."""
    if median <= 0:
        return 1.0
    ratio = value / median
    if ratio <= 1.0:
        return 1.0
    return max(RATIO_FLOOR, 1.0 - (ratio - 1.0) * 0.20)

def score_task(trace: TaskTrace) -> Dict[str, object]:
    medians = median_by_task_type()          # rolling 30d medians, per task_type
    median = medians.get(trace.task_type, 0.0)

    components = {
        "retries_used":        RETRY_DECAY ** trace.retry_count,
        "tokens_consumed":     _ratio_component(trace.tokens_consumed, median_tokens(median)),
        "wall_clock":          _ratio_component(trace.wall_clock_ms, median_wall(median)),
        "knowledge_hits_used": _ratio_component(trace.knowledge_hits, median_hits(median)),
    }

    total_weight = sum(WEIGHTS.values())
    total = round(100.0 * sum(components[k] * WEIGHTS[k] for k in components) / total_weight, 1)
    return {"total": total, "components": components}
```

Each component is `0.0–1.0`; `total` is `0.0–100.0` at one decimal place. A trace with no
`task_type` falls back to the global medians, and a trace with zero medians scores `1.0` on the three
ratio components rather than being dropped.

## 3. Persistence: `metrics/quality.jsonl`

A post-task hook runs **after every task completion**, before the run is committed to the ledger. It
is fire-and-forget: a failure inside the hook is logged and swallowed, and never alters the task's
`success` verdict or exit code. The hook calls `score_task(trace)` and appends exactly one JSON line:

```json
{"task_id": "t-2024-0517-0042", "task_type": "repo_triage", "success": true, "quality_score": 87.5, "components": {"retries_used": 0.5, "tokens_consumed": 1.0, "wall_clock": 0.84, "knowledge_hits_used": 1.0}, "retry_count": 1, "tokens_consumed": 4120, "wall_clock_ms": 4210, "knowledge_hits": 3}
```

### 3.1 Record fields

| Field | Type | Notes |
| --- | --- | --- |
| `task_id` | str | Unique task identifier, matches the run ledger |
| `task_type` | str | Drives both median lookup and `--by task_type` grouping |
| `success` | bool | Copied verbatim from the run verdict; never recomputed here |
| `quality_score` | float | `total` from `score_task`; 0–100, one decimal place |
| `components` | object | The four component values, verbatim from `score_task` |
| `retry_count` | int | Number of retries observed for this task |
| `tokens_consumed` | int | Total tokens billed for the task |
| `wall_clock_ms` | int | Wall-clock task duration in milliseconds |
| `knowledge_hits` | int | Knowledge-base hits used by the task |

Lines are appended, never rewritten; `metrics/quality.jsonl` is rotated daily alongside the other
metric streams.

## 4. CLI: `quality report`

`quality report` aggregates a trailing window of `metrics/quality.jsonl`, grouped by task type.

```
quality report --window 7d --by task_type
```

| Flag | Default | Notes |
| --- | --- | --- |
| `--window` | `24h` | Trailing window; accepts `h`, `d`, `w` suffixes |
| `--by` | `task_type` | Grouping key; `task_type` is the only supported value today |

Per task type the report prints the count of records, the p50 and p90 of `quality_score`, and a
`drifting` flag set when that type's p90 has risen by more than 20% relative to the same window one
week earlier. A type with no comparable prior window is reported as `drifting: -` rather than `false`.

```
$ quality report --window 7d --by task_type
task_type        n    p50     p9