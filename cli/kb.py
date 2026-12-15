## `kb`

A `kb` CLI subcommand group is registered in the same argparse entrypoint as the
existing command groups (cli/main.py) and exposes five subcommands:

- `kb search <query>` — BM25 scoring over the store plus a signature match
  against `trigger_signature`, printing the top 10 matches with each hit's id,
  category, confidence, and `hit_count`.
- `kb add <key> <value> --category <c>` — inserts a new entry under the given
  category and prints its id.
- `kb forget <id>` — removes the entry with the given id from the store.
- `kb stats` — prints the total entry count, the per-category breakdown, the
  top 10 entries by `hit_count`, and the entries untouched for 30+ days.
- `kb export --json <path>` — writes the whole store to `--json <path>` as JSON.

Every subcommand accepts `--json` so the output can be consumed by dashboards
and scripts instead of the human-readable table.

Exit codes are 0 on success and 1 on failure (unknown id, empty result set,
unwritable export path), so the group is scriptable in CI.

All five subcommands read and write the same JSONL store used by
collector.py.

`kb search` is wired into the task planner: before a planning prompt is built,
the planner runs the same BM25 + signature retrieval over the query and
injects the top-2 hits into the prompt as 'prior art', so the plan is drafted
against existing playbooks rather than from scratch.