## `kb`

A `kb` CLI subcommand group is registered in the main argparse entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
five verbs:

- `kb add <kind> <key> <value> [--source-task-id=X]` — appends a new entry to
  `entries.jsonl`, recording the kind, key and value, and linking it to the
  originating trace when `--source-task-id` is given.
- `kb query <text> [--k=5] [--min-confidence=0.3]` — the retrieval verb of the
  group: runs a substring plus token-overlap search over `entries.jsonl` and
  prints the ranked hits, most confident first, each with its score, up to `--k`
  results and dropping anything below `--min-confidence`.
- `kb stats` — prints the total entry count, the growth rate (entries added per
  day over the observed window), the breakdown by `kind`, the top 5 recurring
  patterns by `hit_count`, and the zero-hit entries older than 14 days.
- `kb prune [--older-than=90d] [--min-hits=0]` — garbage collection: drops
  entries older than `--older-than` whose `hit_count` is at or below
  `--min-hits`, rewriting `entries.jsonl` without them.
- `kb distill [--min-occurrences=3] [--since=7d] [--apply]` — reads
  `knowledge/entries.jsonl`, clusters entries by category and `prompt_hash`, and
  emits candidate rules as markdown to `knowledge/rules/drafts/<date>.md`, one
  per line, in the form
  `IF <pattern> THEN <action> (observed N times, avg latency Xms, success Y%)`.
  Only clusters seen at least `--min-occurrences` times within `--since` are
  emitted. With `--apply`, a draft rule is moved into
  `config/rules/active.yaml` after human review, removing it from the draft
  file.

Every verb accepts `--json`, which suppresses the human-readable table and emits
the same payload as a single JSON document on stdout, so all five verbs can be
driven directly from agents and shell pipelines. On success each verb prints a
single one-line summary (or the JSON document under `--json`) and exits non-zero
on error. The group is registered in the same argparse entrypoint as the
existing commands, so it is discoverable via `--help` and scriptable in CI.

Entries are stored as one JSON document per line in `entries.jsonl` with the
schema:

```json
{
  "id": "ent_01J...",
  "kind": "string",
  "key": "string",
  "value": "string",
  "source_task_ids": ["string"],
  "hit_count": 0,
  "confidence": 0.0,
  "created_at": "2024-01-01T00:00:00Z",
  "last_hit_at": null
}
```

`kb add` only appends to `entries.jsonl`; `kb query` reads it and bumps
`hit_count`/`last_hit_at` on the entries it returns; `kb stats` only reads it;
`kb prune` reads it and rewrites it in place; `kb distill` only reads it and
writes the drafts file (and, under `--apply`, `config/rules/active.yaml`).

Each stored entry also carries a canonical prompt template with `{{slots}}`
derived from the observed args of the traces it was mined from, so retrieval can
inject it directly into the planner prompt for matching intents.