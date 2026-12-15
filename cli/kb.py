## `kb`

A `kb` CLI subcommand group is registered in the same argparse entrypoint as the
existing command groups (cli/main.py) and exposes five subcommands:

- `kb list [--tag X] [--min-count N]` — tabular dump of entries sorted by usage
  count, optionally filtered by tag and by a minimum usage count.
- `kb search <query>` — substring plus token-overlap search over entry titles and
  step signatures, printing the top 10 matches with each hit's id, category, and
  usage count.
- `kb show <id>` — prints the full JSON for a single entry.
- `kb seed --from-traces --min-count 3` — runs the Ingestor from ingest.py over
  recent traces and writes the resulting new entries to
  `knowledge/entries.jsonl`.
- `kb stats` — prints the total entry count, the top-10 most reused signatures,
  and the percentage of today's tasks that matched an existing KB entry (the
  'KB hit rate').

Every subcommand accepts `--json` so the output can be consumed by dashboards
and scripts instead of the human-readable table.

Exit codes are 0 on success and 1 on failure (unknown id, empty result set,
unwritable seed target), so the group is scriptable in CI.

All five subcommands read and write the same JSONL store used by collector.py
(`knowledge/entries.jsonl`), and `kb seed` appends to that same file rather than
replacing it.

`kb search` is wired into the task planner: before a planning prompt is built,
the planner runs the same substring + token-overlap retrieval over the query and
injects the top-2 hits into the prompt as 'prior art', so the plan is drafted
against existing playbooks rather than from scratch.