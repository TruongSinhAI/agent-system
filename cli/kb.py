## `kb`

A `kb` CLI command group is registered in the main argparse/typer entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
four subcommands:

- `kb add <text> --tags a,b --type rule|fact|procedure` — manual capture: appends
  a new knowledge-base entry from the given `<text>` body, tagged with the
  comma-separated `--tags` list and classified under the given `--type` cluster.
- `kb query "<text>" --top-k 5` — semantic search over the stored entries,
  printing one line per match with its id, score, and text, limited to the top
  `--top-k` (default `5`) results.
- `kb stats` — prints knowledge-base health metrics: the entry count, the growth
  rate, the top tags by frequency, and the most-seen entries.
- `kb promote <id>` — marks the entry with the given id as a standing rule, so it
  is injected into future prompts.

`kb query` is wired into the task executor: for each new task, the executor runs
the query over the task text and prepends the top-3 matching entries to the
system prompt as a `Relevant prior solutions` block. Each injection is logged
with the entry id, so the most-seen entries reported by `kb stats` are
measurable.

Every `kb` invocation, whichever verb runs, finishes by printing a one-line
summary of the knowledge-base size and the top-5 most-hit entries.