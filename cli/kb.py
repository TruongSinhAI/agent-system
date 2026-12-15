## `kb`

A `kb` CLI subcommand group is registered in the same argparse entrypoint as the
existing command groups (cli/main.py) and exposes the following subcommands:

- `kb list [--tag X] [--min-count N]` — tabular dump of entries sorted by usage
  count, optionally filtered by tag and by a minimum usage count.
- `kb search <query> [--k 5]` — substring plus token-overlap search over entry
  titles and step signatures, printing the top K matches (default 10, overridable
  with `--k`) with each hit's id, category, retrieval score, and usage count, so
  retrieval quality can be inspected directly.
- `kb show <id>` — prints the full JSON for a single entry.
- `kb seed --from-traces --min-count 3` — runs the Ingestor from ingest.py over
  recent traces and writes the resulting new entries to
  `knowledge/entries.jsonl`.
- `kb ingest [--since 7d] [--dry-run]` — backfills entries from the task logs for
  the given window (default 7d); with `--dry-run` it reports the entries that
  would be created without writing anything.
- `kb ingest --watch` — tails the task log and ingests new entries in real time
  instead of running a bounded backfill.
- `kb stats` — prints the total entry count, the growth rate, the top intents,
  the median retrieval score, the top-10 most reused signatures, and the
  percentage of today's tasks that matched an existing KB entry (the 'KB hit
  rate').
- `kb export --format jsonl` — writes the store out in the requested format
  (currently `jsonl`) for backup or hand-off to other systems.
- `kb dedupe [--threshold 0.92]` — merges near-duplicate entries whose similarity
  exceeds the threshold, keeping the higher-usage copy.

Every subcommand accepts `--json` so the output can be consumed by dashboards
and scripts instead of the human-readable table.

Exit codes are 0 on success and 1 on failure (unknown id, empty result set,
unwritable seed target), so the group is scriptable in CI.

All subcommands read and write the same JSONL store used by collector.py
(`knowledge/entries.jsonl`), and `kb seed`, `kb ingest`, and `kb ingest --watch`
append to that same file rather than replacing it; `kb dedupe` rewrites it in
place.

`kb search` is wired into the task planner: before a planning prompt is built,
the planner runs the same substring + token-overlap retrieval over the query and
injects the top-2 hits into the prompt as 'prior art', so the plan is drafted
against existing playbooks rather than from scratch.