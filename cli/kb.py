## `kb`

A `kb` CLI command group is registered in the main argparse/click entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
four subcommands:

- `kb search <query> [--top-k 5]` — BM25 retrieval over `knowledge/entries.jsonl`,
  returning the top-k matching entries together with the match `count` and the
  `p95` retrieval score for the result set.
- `kb stats` — prints the entry count broken down by `task_type`, the growth in
  entries over the last 30 days, and the top-10 most-reused patterns.
- `kb export --format md [--out <path>]` — renders the top patterns into a
  markdown prompt-context file (default `knowledge/prompt-context.md`).
- `kb prune --below-count 3` — archives low-signal entries whose reuse count is
  below the given threshold (default 3) into `knowledge/archive.jsonl`.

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
  "created_at": "2024-01-01T00:00:00Z",
  "last_hit_at": null
}
```

`kb search` reads the file and bumps `reuse_count`/`last_hit_at` on the entries
it returns; `kb stats` and `kb export` only read it; `kb prune` moves the
matching lines to `knowledge/archive.jsonl`.

`kb search` is wired into the agent's system prompt builder: before each task,
the builder runs the same BM25 retrieval over the task query and injects the
top-k entries (k=5 by default) into the system prompt before the task text, so
every task is drafted against existing entries rather than from scratch.