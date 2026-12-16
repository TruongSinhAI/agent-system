## `kb`

A `kb` CLI command group is registered in the main argparse/typer entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
four subcommands:

- `kb list --intent-class X --limit N` — tabular listing of the stored entries,
  one row per entry with its key, kind and hit count, optionally restricted to a
  single `--intent-class` cluster and capped at `--limit` rows.
- `kb stats` — prints knowledge-base health metrics: the total entry count,
  growth over the last 7 and 30 days, the top 10 most-reused signatures, and the
  stale entries that have never been retrieved in 30 days.
- `kb promote <id>` — marks the entry with the given `<id>` as a preferred
  pattern, so the planner must consider it first when matching intents.
- `kb prune --older-than 90d --unused` — archives low-value entries: those older
  than the given `--older-than` window (default `90d`) and, with `--unused`,
  those never retrieved, are moved out of the store into
  `knowledge_archive.jsonl`.

Every `kb` invocation, whichever verb runs, finishes by printing a one-line
summary of the knowledge-base size and the top-5 most-hit entries.