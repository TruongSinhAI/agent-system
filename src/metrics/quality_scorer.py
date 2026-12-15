# Quality Scoring: `score_task`, `metrics/quality.jsonl`, and `metrics quality`

## 1. Purpose

Success rate is saturated at 100% and carries no signal. A task that reports `success` may still have
taken three times the median wall clock, burned ten times the median token budget for its task type,
retried four times, been rewritten by a human, or been rated 2/5 by the user who waited for it. The
binary success/failure flag is therefore **kept unchanged** — it remains the gate — and a **per-task
QualityIndex** is computed alongside it, independent of that flag, from a weighted z-score composite
over five observables:

- **latency_z** — wall clock, z-scored against the rolling `task_type` distribution
- **token_z** — tokens consumed, z-scored against the rolling `task_type` distribution
- **retry_count** — raw retries, decayed
- **human_edit_distance** — normalized edit distance between the emitted artifact and the first draft
- **user_rating** — explicit rating when present, otherwise neutral

`QualityIndex` is an observability signal only. It never changes a run's `success` verdict and is never
part of the gate.

> This section supersedes the earlier five-component composite (correctness / efficiency / autonomy /
> artifact completeness / confidence), the four-component `retries_used` / `tokens_consumed` /
> `wall_clock` / `knowledge_hits_used` blend, the `metrics/quality_scores` table, and the
> `output_non_empty` / `schema_valid` / `latency_within_p95` / `no_retries` / `no_user_edit` blend.
> Those are not implemented; the schema below replaces them.

> §5 further redefines the *verdict* itself as `binary_exit_ok AND verifier_pass`. The flag keeps its
> name and its position as the gate; what changes is that a clean exit alone no longer satisfies it.
> The QualityIndex in this section remains a pure observability signal and is never part of the gate.

## 2. `score_task`

`score_task` is a single-pass, side-effect-free function. It never mutates the trace, never raises on
malformed input, and never changes a run's `success` verdict. It returns the five raw observables plus
the composite.

```python
WEIGHTS = {
    "latency_z":            0.30,
    "token_z":              0.25,
    "retry_count":          0.20,
    "human_edit_distance":  0.15,
    "user_rating":          0.10,
}

RETRY_DECAY   = 0.5     # 0 retries -> 1.0, 1 -> 0.5, 2 -> 0.25, 3 -> 0.125
Z_CAP         = 3.0     # |z| clamped; a 6-sigma outlier is not 6x worse than a 3-sigma one
NEUTRAL_RATING = 3.0    # unrated tasks score neutral, never zero

def _z(value: float, mu: float, sigma: float) -> float:
    """Signed z-score, clamped to +-Z_CAP. A missing or degenerate distribution is neutral."""
    if sigma <= 0:
        return 0.0
    return max(-Z_CAP, min(Z_CAP, (value - mu) / sigma))

def score_task(task: TaskTrace) -> Dict[str, object]:
    dist = rolling_dist(task.task_type)     # rolling 30d mu/sigma, per task_type

    latency_z           = _z(task.wall_clock_ms, dist.mu_wall, dist.sigma_wall)
    token_z             = _z(task.tokens_consumed, dist.mu_tokens, dist.sigma_tokens)
    retry_count         = RETRY_DECAY ** task.retry_count
    human_edit_distance = min(1.0, task.edit_distance / max(1, task.artifact_len))
    user_rating         = (task.rating / 5.0) if task.rating else NEUTRAL_RATING / 5.0

    # z-scores are signed: map to 0-1 so a fast/cheap task is not punished for being negative.
    comp = {
        "latency_z":           _sigmoid_side(latency_z),
        "token_z":             _sigmoid_side(token_z),
        "retry_count":         retry_count,
        "human_edit_distance": 1.0 - human_edit_distance,
        "user_rating":         user_rating,
    }

    total_weight = sum(WEIGHTS.values())
    index = round(100.0 * sum(comp[k] * WEIGHTS[k] for k in comp) / total_weight, 1)
    return {
        "latency_z":           latency_z,
        "token_z":             token_z,
        "retry_count":         retry_count,
        "human_edit_distance": human_edit_distance,
        "user_rating":         user_rating,
        "index":               index,
    }
```

`_sigmoid_side` maps a signed z onto `0.0–1.0` with `1.0` at `z = 0` and `0.0` at `z = -Z_CAP`, so
latency and token contribute symmetrically around the cohort median. `index` is `0.0–100`.

## 3. `metrics/quality.jsonl`

The task completion hook appends one record per task, successful or not:

```json
{"ts":"2024-05-11T09:14:03Z","task_id":"t_88f2","task_type":"repo_migrate","success":true,
 "latency_z":-0.41,"token_z":1.87,"retry_count":0.5,"human_edit_distance":0.22,
 "user_rating":0.8,"index":61.3}
```

Records are append-only. The gate reads `success`; nothing in this file is read by the gate.

## 4. `metrics quality`

```
metrics quality --window 7d --top 20
```

Prints the `--top` (default 20) **lowest-scoring successful tasks** in `--window` (default `7d`),
oldest-window first, with the five components and the composite:

```
task_id    type           lat_z   tok_z  retry  edit   rating  index
t_88f2     repo_migrate   -0.41   1.87   0.50   0.22   0.80    61.3
t_91c0     doc_gen         2.10  -0.30   0.25   0.61   0.40    48.9
...
20 of 4,118 successful tasks in window 7d
```

Filtering to `success == true` is deliberate: the command answers "which passing tasks were
expensive, messy, or disliked", not "which tasks failed".

## 5. `--regress`

```
metrics quality --window 7d --regress
```

Compares the