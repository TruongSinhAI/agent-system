## `kb`

A `kb` CLI subcommand group is registered in the same argparse entrypoint as the
existing command groups (cli/main.py) and exposes the following subcommands:

- `kb add --text <text> | --file <path>` — creates a new entry from an inline
  string or from the contents of a file; `--tags` accepts a comma-separated list
  and `--title` overrides the derived title. The entry is written as a single
  JSON document under `knowledge/entries/`.
- `kb search <query> [--top-k 5]` — substring plus token-overlap search over
  entry titles, bodies, and tags, printing the top K matches (default 5) with
  each hit's id, title, tags, hit count, and retrieval score, and bumping
  `hit_count`/`last_hit_at` on the entries returned.
- `kb ingest [--since 7d]` — reads `data/ledger/tasks.jsonl` for the given
  window (default 7d), clusters the tasks by `prompt_hash` and `task_type`, and
  emits one candidate entry per cluster for human/LLM approval; candidates are
  written to `knowledge/candidates/*.json` and are not promoted into
  `knowledge/entries/` until approved.
- `kb prune [--stale-days 90]` — drops entries that have not been hit in the
  given number of days (default 90), reporting the ids removed.
- `kb stats` — prints the total entry count, entries added in the last 7 days,
  the top tags, the top-10 most hit entries, the median retrieval score, and the
  number of pending candidates awaiting approval.

Every subcommand accepts `--json` so the output can be consumed by dashboards
and scripts instead of the human-readable table.

Exit codes are 0 on success and 1 on failure (unknown id, empty result set,
unwritable entry directory), so the group is scriptable in CI.

Entries are stored one JSON document per entry in `knowledge/entries/*.json`
with the schema:

```json
{
  "id": "ent_01J...",
  "title": "string",
  "body": "string",
  "tags": ["string"],
  "source_task_ids": ["string"],
  "created_at": "2024-01-01T00:00:00Z",
  "hit_count": 0,
  "last_hit_at": null
}
```

`kb add` writes a new file per entry, `kb ingest` writes candidates only, and
`kb prune` deletes the files for the stale ids; nothing else rewrites the
directory in place.

`kb search` is wired into the agent's system prompt builder: before each task,
the builder runs the same substring + token-overlap retrieval over the task
query and injects the top-k entries (k=5 by default) into the system prompt
before the task text, so every task is drafted against existing entries rather
than from scratch.