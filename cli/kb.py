## `kb`

A `kb` CLI subcommand group is registered in the main argparse entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
four subcommands:

- `kb add --intent "..." --solution "..." [--tags a,b]` — manual capture: appends
  a new entry to `entries.jsonl`, recording the intent, the solution and the
  comma-separated `tags`, and linking it to the originating trace when run from
  inside a task.
- `kb search --query "..." --top-k 5` — the retrieval verb of the group: runs a
  substring plus token-overlap search over `entries.jsonl` and returns the
  ranked entries with their similarity scores, most similar first, up to
  `--top-k` results.
- `kb stats` — prints the total entry count, the tag distribution, the
  most-reused entries by `hit_count`, and the stale entries (unused for more
  than 30 days).
- `kb promote --id <id>` — marks an entry as canonical/pinned so it is always
  injected into the planning prompt, regardless of query similarity.

`kb search` is wired into the task-planning stage: before the planner prompt is
assembled, the stage calls the same retrieval routine with the task statement as
the query, and the top-3 matching entries (plus every pinned entry) are
prepended to the planner context.

Every subcommand accepts `--json`, which suppresses the human-readable table and
emits the same payload as a single JSON document on stdout, so all four
subcommands can be driven directly from agents and shell pipelines. On success
each subcommand prints a single one-line summary (or the JSON document under
`--json`) and exits non-zero on error. The group is registered in the same
argparse entrypoint as the existing commands, so it is discoverable via
`--help` and scriptable in CI.

Entries are stored as one JSON document per line in `entries.jsonl` with the
schema:

```json
{
  "id": "ent_01J...",
  "intent": "string",
  "solution": "string",
  "tags": ["string"],
  "source_task_ids": ["string"],
  "hit_count": 0,
  "confidence": 0.0,
  "pinned": false,
  "created_at": "2024-01-01T00:00:00Z",
  "last_hit_at": null
}
```

`kb add` only appends to `entries.jsonl`; `kb search` reads it and bumps
`hit_count`/`last_hit_at` on the entries it returns; `kb stats` only reads it;
`kb promote` reads it and flips `pinned` on the named entry in place.

Each stored entry also carries a canonical prompt template with `{{slots}}`
derived from the observed args of the traces it was mined from, so retrieval can
inject it directly into the planner prompt for matching intents, and pinned
entries are injected unconditionally.