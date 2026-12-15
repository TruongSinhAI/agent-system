# Auto-Curation Pipeline

Runs after each task batch and on a nightly cron, distilling raw task runs into durable knowledge-base entries.

## 1. Entry schema

```json
{
  "id": "kb_01J9X...",
  "task_signature": "shell_edit|test_run|shell_edit",
  "outcome": "success",
  "duration_ms": 18422,
  "tokens_used": 9310,
  "retry_count": 1,
  "strategy_notes": "Apply the edit before running tests; re-run only the failing subset.",
  "source_task_ids": ["t_8812", "t_8813", "t_8840"],
  "created_at": "2025-06-01T02:00:00Z",
  "hit_count": 4
}
```

Field rules:

- `task_signature` — normalized task type plus the ordered tool sequence, lowercased, deduplicated of volatile ids/paths, joined with `|`.
- `outcome` — `success` | `failure` | `partial`.
- `duration_ms`, `tokens_used` — medians across the grouped runs, not sums.
- `retry_count` — median retry count of the winning runs.
- `strategy_notes` — free text, hard-capped at 400 characters by the summarization pass.
- `source_task_ids` — capped at 50 ids, newest first.
- `hit_count` — increments on every upsert of an existing signature; never resets.

## 2. Pipeline

1. **Collect.** Pull today's 651 tasks from the run log.
2. **Group.** Bucket by `task_signature`.
3. **Filter.** Keep only signatures with `>= 3` occurrences. Everything else is discarded for this cycle.
4. **Summarize.** For each surviving signature, run one LLM summarization pass over its successful runs to extract the winning strategy — the shortest successful tool sequence. Fixed prompt, temperature 0.
5. **Dedupe.** Hash the signature (`sha256(task_signature)[:16]`) and look it up in the knowledge base.
6. **Upsert.** New signature → insert with `hit_count = 1`, `created_at = now`. Existing → update `strategy_notes`, medians, `source_task_ids`, and increment `hit_count`.

## 3. Summarization prompt (fixed)

```
You are distilling one repeated task pattern into a reusable strategy.

Task signature: {{signature}}
Successful runs: {{runs_as_json}}

Return only the shortest tool sequence that reached success, then one
sentence of guidance. No preamble, no markdown, max 400 characters.
```

## 4. CLI

```
kb curate --since 24h [--dry-run]
```

- `--since` accepts `24h`, `7d`, or an ISO timestamp.
- `--dry-run` prints the grouped signatures, the counts, and the proposed upserts without writing.

## 5. Scheduling

- Post-batch hook: fires after each task batch completes.
- Nightly cron: `0 2 * * *` — `kb curate --since 24h`.

The two are idempotent against each other because step 5 keys on the signature hash.