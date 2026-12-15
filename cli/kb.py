## `kb`

A `kb` CLI command group is registered in the main argparse/click entrypoint
(cli/main.py) as a top-level `kb` command alongside the existing command groups,
and exposes the following verbs:

- `kb query <text> [--top-k N]` — hybrid retrieval over `knowledge/base.jsonl`
  (BM25 scoring plus an optional embedding similarity pass), printing the top-N
  matches (default 5) with each entry's id, tags, and the stored tool sequence.
- `kb search <query> --top-k 5` — the retrieval verb of the group: runs the same
  hybrid lookup and prints a one-line summary (`N matches, top: <id>`) plus the
  matching ids when `--top-k` is raised above 1.
- `kb add --text "..." --tags a,b --task-type X` — appends a new entry to
  `knowledge/base.jsonl`, assigning it an id, stamping `created_at`/`last_hit_at`,
  and recording the supplied tags and task type.
- `kb promote <id> --rule` — lifts a knowledge entry into a permanent rule,
  appending it to `rules/active.md` with its id, tags, and tool sequence intact.
- `kb stats` — prints the entry count, the growth rate (entries per day over the
  trailing window), the top tags by frequency, the most-retrieved entries, and
  the age of the last ingest.
- `kb harvest --since 7d --min-count 3` — mines the trace log for task shapes
  seen `--min-count` or more times within the trailing `--since` window and
  promotes each recurring shape into a playbook entry, reusing an existing entry
  when the shape matches and incrementing its hit count otherwise; candidate
  entries are proposed for approval before they are written.
- `kb list --sort frequency` — lists playbook entries, ordered by `--sort` key
  (`frequency`, `recent`, or `id`), printing id, title, tags, and hit count.
- `kb show <id>` — prints a single playbook entry: the stored playbook, its hit
  count, average duration, and average cost.
- `kb prune --older-than 90d --hits 0` — removes entries older than
  `--older-than` whose hit count is at or below `--hits`, writing a backup of the
  removed lines alongside `knowledge/base.jsonl`. `kb prune --stale 90d` is the
  shorthand form that prunes everything not touched in the trailing window.

The group is registered in the same argparse/click entrypoint as the existing
commands, so it is discoverable via `--help` and scriptable in CI. Every verb
prints a single one-line summary on success and exits non-zero on error, so it
can be driven directly from agents and shell pipelines.

Entries are stored as one JSON document per line in `knowledge/base.jsonl`
with the schema:

```json
{
  "id": "ent_01J...",
  "title": "string",
  "body": "string",
  "task_type": "string",
  "tags": ["string"],
  "tool_sequence": ["string"],
  "source_task_ids": ["string"],
  "reuse_count": 0,
  "confidence": 0.5,
  "created_at": "2024-01-01T00:00:00Z",
  "last_hit_at": null
}
```

`kb add` appends a line; `kb query` and `kb search` read the file and bump
`reuse_count`/`last_hit_at` on the entries they return; `kb promote` reads the
store and appends to `rules/active.md`; `kb stats` only reads it; `kb harvest`
appends or updates entries; `kb list` and `kb show` only read it; `kb prune`
rewrites the store.

Each playbook entry also stores a canonical prompt template with `{{slots}}`
derived from the observed args of the traces it was mined from, so retrieval can
inject it directly into the planner prompt for matching intents.

`kb query` is wired into the task planner: before execution, the planner runs
the same hybrid retrieval over the task query and injects the top-3 matching
entries into the system prompt before the task text, so every task is drafted
against existing entries rather than from scratch.