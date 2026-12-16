## `kb`

A `kb` CLI command group is registered in the main argparse/typer entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
four subcommands:

- `kb search <query> [--k 5] [--type tool|prompt|rule]` — ranks knowledge-base
  entries against `<query>` with BM25 over `knowledge/base.jsonl`, falling back
  to embedding similarity when the lexical score is empty, returning the top
  `--k` (default `5`) matches and optionally restricted to a single `--type`
  cluster.
- `kb add --text --tags` — appends a new entry to `knowledge/base.jsonl` from the
  given `--text` body, tagged with the comma-separated `--tags` list.
- `kb stats` — prints knowledge-base health metrics: the total entry count, the
  growth rate, the top tags by frequency, and the hit rate.
- `kb export --format md` — serialises the store to the given `--format`
  (`md`), emitting one Markdown section per entry.

`kb search` is wired into the agent's task planner: before a plan is emitted, the
planner runs the search over the current task text and injects the top-3 matching
entries into the system prompt as a `Relevant prior solutions` block. Each
injection is logged with the entry id, so the hit rate reported by `kb stats` is
measurable.

Every `kb` invocation, whichever verb runs, finishes by printing a one-line
summary of the knowledge-base size and the top-5 most-hit entries.