## `kb`

A `kb` CLI subcommand group is registered in the same argparse entrypoint as the
existing command groups (cli/main.py) and exposes six subcommands:

- `kb add <text> [--tags]` — inserts a new entry with the given text and optional
  tags, and prints its id.
- `kb search <query> [--k N]` — BM25 scoring over the store plus a signature match
  against `trigger_signature`, printing the top `N` matches (default 10) with each
  hit's id, category, confidence, and `hit_count`.
- `kb list --sort hits` — lists every entry, ordered by `hit_count` descending.
- `kb stats` — prints the total entry count, the hit rate, the average hits per
  entry, and the top 10 most reused entries, then appends a one-line summary to
  `logs/kb_daily.log` so growth is tracked over time.
- `kb export --format jsonl` — writes the whole store to the given path as JSONL.
- `kb prune --stale-days 90 --dry-run` — removes entries untouched for the given
  number of days; with `--dry-run` it only reports what would be removed.

Every subcommand accepts `--json` so the output can be consumed by dashboards
and scripts instead of the human-readable table.

Exit codes are 0 on success and 1 on failure (unknown id, empty result set,
unwritable export path), so the group is scriptable in CI.

All six subcommands read and write the same JSONL store used by
collector.py, and `kb stats` appends to the same `logs/` directory.

`kb search` is wired into the task planner: before a planning prompt is built,
the planner runs the same BM25 + signature retrieval over the query and
injects the top-2 hits into the prompt as 'prior art', so the plan is drafted
against existing playbooks rather than from scratch.