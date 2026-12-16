## `kb`

A `kb` CLI subcommand group is registered in the main argparse entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
eleven subcommands:

- `kb add --task-type T --resolution "..." [--tags a,b]` — manual capture:
  appends a new entry to `entries.jsonl`, recording the task type, the
  resolution text (stored as the entry's solution) and the comma-separated
  `tags`, and linking it to the originating trace when run from inside a task.
- `kb search <query> [--k 5] [--tag X]` — the retrieval verb of the group: runs
  a substring plus token-overlap search over `entries.jsonl`, optionally
  restricted to entries carrying `--tag`, and prints the top matches with their
  similarity score and resolution, most similar first, up to `--k` (default 5)
  results.
- `kb stats` — prints the total entry count, the entry growth rate (entries
  added per day over the trailing window), the top tags by frequency, the
  most-retrieved entries by `hit_count`, the hit-rate (share of entries
  retrieved at least once), the top clusters by `task_type` (cluster size and
  share of the corpus), and the stale entries (unused for more than 30 days).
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
  logs, replaying the trailing `--days` window of traces into the store;