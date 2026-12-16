## `kb`

A `kb` CLI command group is registered in the main argparse/typer entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
subcommands:

- `kb add <text> --tags a,b --type rule|fact|procedure` — manual capture: appends
  a new knowledge-base entry from the given `<text>` body, tagged with the
  comma-separated `--tags` list and classified under the given `--type` cluster.
- `kb search <query>` — retrieval over the knowledge base stored in
  `base.jsonl`, using BM25 scoring with an optional embedding hybrid when an
  embedding backend is configured, printing one line per match with its id,
  score, and text.
- `kb query "<text>" --top-k 5` — semantic search over the stored entries,
  printing one line per match with its id, score, and text, limited to the top
  `--top-k` (default `5`) results.
- `kb promote <task_id>` — manually converts a completed run into a reusable
  playbook entry, keyed by the given task id.
- `kb stats` — prints knowledge-base health metrics: the entry count, the growth
  rate, the top tags by frequency, the most-seen entries, and staleness broken
  down by `last_success_at`.
- `kb prune --older-than 90d` — removes entries older than the given age
  threshold, defaulting to `90d`.

`kb query` is wired into the task executor: for each new task, the executor runs
the query over the task text and prepends the top-3 matching entries to the
system prompt as a `Relevant prior solutions` block. Each injection is logged
with the entry id, so the most-seen entries reported by `kb stats` are
measurable.

The group is also documented in the README, listing every verb above with its
flags and the `base.jsonl` backing store.

Every `kb` invocation, whichever verb runs, finishes by printing a one-line
summary of the knowledge-base size and the top-5 most-hit entries.