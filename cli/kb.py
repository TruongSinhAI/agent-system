## `kb`

A `kb` CLI subcommand group is registered in the main argparse entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
eleven subcommands:

- `kb add --intent "..." --solution "..." [--tags a,b]` — manual capture: appends
  a new entry to `entries.jsonl`, recording the intent, the solution and the
  comma-separated `tags`, and linking it to the originating trace when run from
  inside a task.
- `kb search --query "..." --top-k 5` — the retrieval verb of the group: runs a
  substring plus token-overlap search over `entries.jsonl` and returns the
  ranked entries with their similarity scores, most similar first, up to
  `--top-k` results.
- `kb stats` — prints the total entry count, the entry growth rate (entries
  added per day over the trailing window), the top clusters by `task_type`
  (cluster size and share of the corpus), the tag distribution, the
  most-reused entries by `hit_count`, and the stale entries (unused for more
  than 30 days).
- `kb promote --id <id>` — marks an entry as canonical/pinned so it is always
  injected into the planning prompt, regardless of query similarity.
- `kb distill [--apply] [--min-support 5]` — the induction verb of the group:
  clusters knowledge entries by `task_type`, finds patterns occurring in at
  least `--min-support` entries (default 5) within a cluster — the same tool
  sequence, the same retry count and the same output shape — and emits each
  pattern as a candidate rule in markdown to `rules/candidates/*.md`, carrying
  a confidence score and the list of supporting entry IDs. With `--apply`, a
  candidate is promoted into `rules/active.md` (appending the rule body and
  recording the promotion in the rule's front matter) instead of only being
  written to `rules/candidates/`.
- `kb harvest [--days N] [--dry-run]` — backfills entries from the execution
  logs, replaying the trailing `--days` window of traces into the store; under
  `--dry-run` it reports what would be appended without writing anything.
- `kb list [--category X] [--sort hits]` — lists stored entries, optionally
  filtered by `--category` and ordered by `--sort` (`hits` orders by
  `hit_count`, otherwise by recency), one row per entry with id, intent and hit
  count.
- `kb show <id>` — prints the full stored document for a single entry,
  including its tags, source task ids, confidence and prompt template.
- `kb prune --stale-days 90` — archives entries with `hit_count` == 0 whose
  `last_seen` is older than `--stale-days` (default 90), moving them out of
  `entries.jsonl` into the archive.
- `kb merge <id1> <id2>` — folds two entries into one: the surviving entry
  keeps the union of tags and source task ids and the summed hit count, and the
  other id is dropped.
- `kb export --format json|md` — dumps the whole store as a JSON array or as
  markdown for handoff and review.

Every subcommand writes to the same store as collector.py and prints a
one-line summary of the entries added/merged/pruned.

`kb search` is wired into the task-planning stage: before the planner prompt is
assembled, the stage calls the same retrieval routine with the task statement as
the query, and the top-3 matching entries (plus every pinned entry) are
prepended to the planner context.

Every subcommand accepts `--json`, which suppresses the human-readable table and
emits the same payload as a single JSON document on stdout, so all eleven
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
`kb promote` reads it and flips `pinned` on the named entry in place; `kb distill`
reads it and writes only under `rules/` (candidates by default, plus
`rules/active.md` under `--apply`), never mutating `entries.jsonl`; `kb harvest`
appends the backfilled entries; `kb list`, `kb show` and `kb export` only read
it; `kb prune` moves the archived entries out of it; and `kb merge` rewrites the
two named entries in place.

Each stored entry also carries a canonical prompt template with `{{slots}}`
derived from the observed args of the traces it was mined from, so retrieval can
inject it directly into the planner prompt for matching intents, and pinned
entries are injected unconditionally.