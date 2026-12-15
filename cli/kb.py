## `kb`

A knowledge-base CLI is registered in the same argparse entrypoint as the
existing command groups (cli/main.py) and exposes four subcommands:

- `kb search <query>` — BM25 scoring over knowledge/base.json plus the
  playbook summaries, returning the top 5 matches together with each hit's
  score.
- `kb promote <task_id>` — manually converts a task record into a playbook
  entry.
- `kb prune --stale-days 30` — archives entries with no retrieval hits in the
  given window (default 30 days) to knowledge/archive.json.
- `kb stats` — prints the entry count, the hit rate per entry and the top-10
  most retrieved entries.

`kb search` is wired into the task planner: before a planning prompt is built,
the planner runs the same BM25 retrieval over the query and injects the top-2
hits into the prompt as 'prior art', so the plan is drafted against existing
playbooks rather than from scratch.