## `kb`

A `kb` CLI subcommand group is registered in the main argparse entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
four verbs:

- `kb stats` — prints the entry count, the growth rate over the trailing 7 and
  30 days, the top 10 `task_type` values by `seen_count`, and the median
  latency per `task_type`.
- `kb search <query>` — the retrieval verb of the group: runs a substring plus
  token-overlap search over `entries.jsonl` and returns the 5 best matching
  lessons, most recent first.
- `kb promote <entry_id>` — manually promotes the entry with the given id into
  `playbook.md`, appending it with its tags and tool sequence intact.
- `kb export --format markdown` — renders `playbook.md` for human review; the
  only supported value is `markdown`.

Every verb accepts `--json`, which suppresses the human-readable table and emits
the same payload as a single JSON document on stdout, so all four verbs can be
driven directly from agents and shell pipelines. On success each verb prints a
single one-line summary (or the JSON document under `--json`) and exits non-zero
on error. The group is registered in the same argparse entrypoint as the
existing commands, so it is discoverable via `--help` and scriptable in CI.

Entries are stored as one JSON document per line in `entries.jsonl` with the
schema:

```json
{
  "id": "ent_01J...",
  "title": "string",
  "body": "string",
  "task_type": "string",
  "tags": ["string"],
  "tool_sequence": ["string"],
  "source_task_ids": ["string"],
  "seen_count": 0,
  "latency_ms": 0,
  "created_at": "2024-01-01T00:00:00Z",
  "last_hit_at": null
}
```

`kb stats` only reads `entries.jsonl`; `kb search` reads it and bumps
`seen_count`/`last_hit_at` on the entries it returns; `kb promote` reads the
store and appends to `playbook.md`; `kb export` only reads `playbook.md`.

Each promoted entry also carries a canonical prompt template with `{{slots}}`
derived from the observed args of the traces it was mined from, so retrieval can
inject it directly into the planner prompt for matching intents.