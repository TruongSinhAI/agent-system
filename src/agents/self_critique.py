# Agent Pipeline

## Task Pipeline

1. `Plan` — decompose the instruction into ordered steps.
2. `Execute` — run each step, recording tool calls and intermediate output.
3. `Verify` — check step-level success criteria.
4. `SelfCritique` — **post-hook, runs only after a task succeeds.**
5. `Report` — emit the final output to the caller.

### `SelfCritique` (post-hook)

- Trigger: task status == `success`.
- Compares the final output against the original instruction **line-by-line**.
- Lists every requirement that is unmet, partially met, or silently dropped.
- Writes a single line to `knowledge/base.jsonl`:

```json
{"type":"lesson","ts":"2024-06-03T11:02:44Z","task":"T-4471","unmet":["line 3: 'no external deps'"],"lesson":"do not add runtime deps without an explicit allow-list entry","hits":0}
```

- All records carry `type=lesson` and are appended, never rewritten in place.

## CLI

```
agent lessons --top 20
```

Surfaces the 20 most-referenced lessons from `knowledge/base.jsonl`, ranked by `hits` descending, then by recency. Output columns: `hits`, `age`, `lesson`.

## Weekly Job — `lessons-fold`

- Schedule: weekly, Sunday 03:00.
- Selects lessons older than 30 days with `hits == 0`.
- Moves them to `knowledge/archive.jsonl` (append, then delete from the base).
- Keeps `knowledge/base.jsonl` lean so retrieval stays fast and the top-N list stays meaningful.