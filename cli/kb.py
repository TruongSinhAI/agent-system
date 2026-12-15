## `kb`

A knowledge-base CLI is registered in the same argparse entrypoint as the
existing command groups (cli/main.py) and exposes four subcommands:

- `kb harvest [--since 7d] [--limit N]` — batch-runs the extractor over
  historical traces from the window given by `--since` (default 7 days),
  capped at `--limit` traces, and prints the candidate entries as a
  diffable table (one row per candidate, with its id, source trace, and
  extracted text) so it can be reviewed before promotion.
- `kb promote <id>` — approves the candidate with the given id into the
  active KB.
- `kb stats` — prints the entry count, the top 10 entries by `hit_count`,
  and the stale entries (those unused for 30 days).
- `kb search <query> --top-k 5` — BM25 scoring over the store plus a
  signature match against `trigger_signature`, returning the top
  `--top-k` matches (default 5) together with each hit's score and the
  reason it matched.

Every subcommand accepts `--json` so the output can be consumed by dashboards
and scripts instead of the human-readable table.

Exit codes are 0 on success and 1 on failure (unknown id, empty result set,
bad `--since` value), so the group is scriptable in CI.

All four subcommands read and write the same JSONL store used by
collector.py.

`kb search` is wired into the task planner: before a planning prompt is built,
the planner runs the same BM25 + signature retrieval over the query and
injects the top-2 hits into the prompt as 'prior art', so the plan is drafted
against existing playbooks rather than from scratch.