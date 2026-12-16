## `kb`

A `kb` CLI subcommand group is registered in the main argparse/typer entrypoint
(cli/main.py) alongside the existing command groups, and exposes four verbs:

- `kb harvest [--since 7d] [--min-obs 3]` — runs the distillation job over
  `logs/traces.jsonl`, considering only traces newer than the given `--since`
  window (default `7d`) and only patterns observed at least `--min-obs` times
  (default `3`), then prints the new and updated entries it wrote.
- `kb search <query> [--top-k 5]` — retrieval over the knowledge base stored in
  `base.jsonl`, printing one line per match with its id, score, and text,
  limited to the top `--top-k` (default `5`) results.
- `kb promote <id>` / `kb demote <id>` — manual confidence adjustment for a
  single entry, keyed by the given entry id; `promote` raises its confidence and
  `demote` lowers it.
- `kb stats` — prints knowledge-base health metrics: the entry count, coverage
  by intent, and the stale entries older than `30d`.

`kb search` is wired into the planner: before task execution, the planner runs
the query over the task text and injects the retrieved entries into the prompt as
a `proven procedure` block. Each injection is logged with the entry id, so the
coverage by intent reported by `kb stats` is measurable.

The group is also documented in the README, listing every verb above with its
flags and the `base.jsonl` backing store.