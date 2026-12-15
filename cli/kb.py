## `kb`

A `kb` CLI command group is registered in the main argparse/click entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
four verbs:

- `kb add <key> <value> [--tags a,b] [--confidence 0.0-1.0]` — appends a new
  entry to `knowledge/entries.jsonl`, assigning it an id, stamping
  `created_at`/`last_hit_at`, and recording the supplied comma-separated tags
  and confidence score (default `0.5`).
- `kb search <query> [--limit N] [--min-confidence F]` — BM25 retrieval over
  `knowledge/entries.jsonl`, returning ranked matches (default limit 5), each
  with its provenance `source_task_ids`, and filtering out entries whose
  confidence is below the given floor.
- `kb stats` — prints the entry count, the top-20 tags by frequency, the oldest
  and newest entry, and the count of stale entries (more than 30 days since
  last access).
- `kb export --format json|md [--out <path>]` — writes the store either as the
  raw JSONL document or as a human-readable markdown digest (default
  `knowledge/prompt-context.md`).

The group is registered in the same argparse/click entrypoint as the existing
commands, so it is discoverable via `--help` and scriptable in CI.

Entries are stored as one JSON document per line in `knowledge/entries.jsonl`
with the schema:

```json
{
  "id": "ent_01J...",
  "title": "string",
  "body": "string",
  "task_type": "string",
  "tags": ["string"],
  "source_task_ids": ["string"],
  "reuse_count": 0,
  "confidence": 0.5,
  "created_at": "2024-01-01T00:00:00Z",
  "last_hit_at": null
}
```

`kb add` appends a line; `kb search` reads the file and bumps
`reuse_count`/`last_hit_at` on the entries it returns; `kb stats` and
`kb export` only read it.

`kb search` is wired into the task planner: before execution, the planner runs
the same BM25 retrieval over the task query and injects the top-3 matching
entries into the system prompt before the task text, so every task is drafted
against existing entries rather than from scratch.