# Post-Task Reflection Hook

Fires after every successful task completion. Persists a structured knowledge entry to `kb/entries/` when the run is statistically or categorically noteworthy.

## 1. Entry Schema

```json
{
  "id": "kb_<ulid>",
  "task_type": "string",
  "prompt_hash": "sha256:<hex>",
  "tools_used": ["string"],
  "duration_ms": 0,
  "tokens": 0,
  "output_signature": "string",
  "reusable_pattern": "string | null",
  "created_at": "ISO-8601",
  "hit_count": 1
}
```

## 2. Trigger Conditions

Persist only if **either** condition holds:

- **Outlier:** `duration_ms` or `tokens` deviates more than 2 sigma from the running mean for that `task_type`.
- **Novelty:** `task_type` has been observed fewer than 3 times.

Otherwise discard silently.

## 3. Write Budget

- Hard cap: **20 writes per calendar day** (rolling 24h window).
- On cap exhaustion, increment a `dropped_writes` counter and skip persistence.

## 4. Dedupe

- Rolling dedupe on `prompt_hash` using cosine similarity over embedding vectors.
- Similarity **> 0.92** → merge into the existing entry: `hit_count += 1`, refresh `tools_used` union and `output_signature`; do **not** append.
- Similarity **<= 0.92** → append as a new entry.

## 5. Implementation

```python
SIGMA_THRESHOLD = 2.0
NOVELTY_MIN_COUNT = 3
DAILY_WRITE_CAP = 20
MERGE_SIM = 0.92

def on_task_success(task):
    stats = kb.stats_for(task.task_type)          # running mean/var per task_type
    outlier = (
        abs(task.duration_ms - stats.mean_ms) > SIGMA_THRESHOLD * stats.std_ms
        or abs(task.tokens - stats.tokens) > SIGMA_THRESHOLD * stats.std_tokens
    )
    novel = stats.count < NOVELTY_MIN_COUNT
    if not (outlier or novel):
        return

    if kb.writes_today() >= DAILY_WRITE_CAP:
        kb.record_drop()
        return

    vec = embed(task.prompt_hash)
    existing = kb.nearest(vec, threshold=MERGE_SIM)
    if existing:
        existing.hit_count += 1
        existing.tools_used = sorted(set(existing.tools_used) | set(task.tools_used))
        existing.output_signature = task.output_signature
        kb.save(existing)
        return

    kb.save({
        "id": ulid(),
        "task_type": task.task_type,
        "prompt_hash": task.prompt_hash,
        "tools_used": task.tools_used,
        "duration_ms": task.duration_ms,
        "tokens": task.tokens,
        "output_signature": task.output_signature,
        "reusable_pattern": task.reusable_pattern,   # str | null
        "created_at": now_iso(),
        "hit_count": 1,
    })
    kb.stats_for(task.task_type).observe(task)
```

## 6. Invariants

- No write on task failure; hook is bound to the success path only.
- `reusable_pattern` may be `null`; absence is not a write blocker.
- Statistics update on every observed task, not only persisted ones, so sigma baselines stay accurate.
- Merges never create new files; they mutate an existing entry in place.