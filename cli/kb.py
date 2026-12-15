## `kb`

A knowledge-base CLI is registered in the same argparse entrypoint as the
existing command groups (cli/main.py) and exposes four subcommands:

- `kb add <text> --tags a,b` — appends a new entry, tagged with the comma-
  separated list given by `--tags`.
- `kb search <query> --top-k 5` — BM25 scoring over the store, returning the
  top `--top-k` matches (default 5) together with each hit's score.
- `kb stats` — prints the entry count, the tag histogram, the oldest and
  newest entry, and how many entries were injected into the last N prompts.
- `kb prune --stale-days 90` — archives entries with no retrieval hits in the
  given window (default 90 days).

All four subcommands read and write the same JSONL store used by
collector.py, and each accepts `--json` so the output can be consumed by
scripts instead of the human-readable table.

`kb search` is wired into the task planner: before a planning prompt is built,
the planner runs the same BM25 retrieval over the query and injects the top-2
hits into the prompt as 'prior art', so the plan is drafted against existing
playbooks rather than from scratch.