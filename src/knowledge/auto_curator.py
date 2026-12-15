# Auto-Curation Pipeline

Runs after every N=25 completed tasks and appends distilled entries to `knowledge/entries.jsonl`. Curation is fully automatic — no manual pass required.

## 1. Entry schema

```json
{
  "id": "kb_01J9X...",
  "created_at": "2025-06-01T02:00:00Z",
  "task_type": "shell_edit",
  "pattern": "shell_edit|test_run|shell_edit",
  "input_signature_hash": "9f2c1a7d4e8b3061",
  "winning_approach": "Apply the edit before running tests; re-run only the failing subset.",
  "tools_used": ["shell_edit", "test_run"],
  "duration_ms": 18422,
  "confidence": 0.87,
  "source_task_ids": ["t_8812", "t_8813", "t_8840"],
  "seen_count": 4
}
```

Field rules:

- `task_type` — normalized task type, lowercased.
- `pattern` — ordered tool sequence, lowercased, volatile ids/paths stripped, joined with `|`.
- `input_signature_hash` — `sha256(task_type + "|" + pattern)[:16]`. Together with `task_type` this is the dedupe key.
- `winning_approach` — free text, hard-capped at 400 characters by the summarization pass.
- `tools_used` — the shortest successful tool sequence, deduplicated, ordered.
- `duration_ms` — median across the grouped runs, not a sum.
- `confidence` — `successes / (successes + failures + partials)` over the group, clamped to `[0, 1]`, rounded to 2 decimals.
- `source_task_ids` — capped at 50 ids, newest first.
- `seen_count` — increments on every merge of an existing key; never resets. Pruning reads it, nothing else does.

## 2. Public API

Three functions, all side-effect free except for the file append in `distill`/`merge` callers:

```python
def distill(task_result: TaskResult) -> Entry:
    """Build one candidate entry from a single completed task.

    Normalizes task_type and pattern, hashes the input signature, and runs
    the fixed summarization prompt over the task's successful tool trace.
    Never touches the knowledge base; returns the entry only.
    """

def merge(entry: Entry, existing: Entry | None) -> Entry:
    """Fold a candidate into an existing entry, or pass it through.

    If existing is None, returns entry unchanged (seen_count already 1).
    Otherwise recomputes medians and confidence across both, prepends new
    source_task_ids (capped at 50), overwrites winning_approach when the
    new confidence is >= the old, and increments seen_count.
    """

def prune(min_seen: int = 3, max_age_days: int = 90) -> list[Entry]:
    """Return the entries that should be dropped from the knowledge base.

    Drops an entry when seen_count < min_seen or created_at is older than
    max_age_days. Pure: reads nothing, writes nothing, returns the list so
    the caller decides whether to rewrite entries.jsonl.
    """
```

## 3. Pipeline

1. **Collect.** Buffer completed task results in memory; flush at N=25.
2. **Distill.** Call `distill(task_result)` for each buffered result.
3. **Group.** Bucket the candidates by `input_signature_hash + task_type`.
4. **Summarize.** For each surviving bucket, run one LLM summarization pass over its successful runs to extract the winning strategy — the shortest successful tool sequence. Fixed prompt, temperature 0.
5. **Dedupe.** Look up each bucket's key in the loaded knowledge base.
6. **Merge.** New key → insert with `seen_count = 1`. Existing key → `merge(entry, existing)` and overwrite in place; never append a duplicate line.
7. **Persist.** Append only genuinely new entries to `knowledge/entries.jsonl`; rewritten entries go through a full-file rewrite so the file stays one JSON object per line, keyed uniquely.

## 4. Summarization prompt (fixed)

```
You are distilling one repeated task pattern into a reusable strategy.

Task type: {{task_type}}
Pattern: {{pattern}}
Successful runs: {{runs_as_json}}

Return only the shortest tool sequence that reached success, then one
sentence of guidance. No preamble, no markdown, max 400 characters.
```

## 5. Wiring into the executor

`src/core/executor.py` calls the curator from the task completion hook. The hook is fire-and-forget: a curator failure must never fail the task.

```python
# src/core/executor.py
from kb.curator import distill, merge, KB_PATH

CURATE_EVERY = 25
_buffer: list[TaskResult] = []

def _on_task_complete(task_result: TaskResult) -> None:
    _buffer.append(task_result)
    if len(_buffer) < CURATE_EVERY:
        return
    batch, _buffer[:] = _buffer[:], []
    try:
        kb = KB_PATH.load()
        for result in batch:
            entry = distill(result)
            key = (entry["input_signature_hash"], entry["task_type"])
            existing = kb.get(key)
            kb[key] = merge(entry, existing)
        KB_PATH.write(kb)
    except Exception:
        log.warning("curate failed", exc_info=True)
```

`_on_task_complete` is registered on the same completion event that drives the post-batch hook, so the knowledge base grows as a side effect of normal task execution.

## 6. CLI

```
kb curate [--dry-run]
kb prune [--min-seen 3] [--max-age-days 90] [--dry-run]
```

- `--dry-run` prints the grouped signatures, the counts, and the proposed inserts/merges without writing.
- `kb prune` prints the entries returned by `prune()` and, without `--dry-run`, rewrites `entries.jsonl` without them.

## 7. Scheduling

- Post-batch hook: fires after every 25 completed tasks (`CURATE_EVERY`).
- Nightly cron: `0 2 * * *` — `kb prune` only, to reclaim stale and low-signal entries.

The two are idempotent against each other because step 5 keys on `input_signature_hash + task_type` and merges rather than appends.