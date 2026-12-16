## `kb`

A `kb` CLI subcommand group is registered in the main argparse/typer entrypoint
(cli/main.py) alongside the existing command groups, and exposes six verbs:

- `kb harvest [--since 7d] [--min-obs 3]` — runs the distillation job over
  `logs/traces.jsonl`, considering only traces newer than the given `--since`
  window (default `7d`) and only patterns observed at least `--min-obs` times
  (default `3`), then prints the new and updated entries it wrote.
- `kb search <query> [--top-k 5]` — retrieval over the knowledge base stored in
  `base.jsonl`, printing one line per match with its id, score, and text,
  limited to the top `--top-k` (default `5`) results.
- `kb learn [--since 7d] [--min-count 3]` — clusters knowledge base entries by
  `task_signature` over entries touched within the given `--since` window
  (default `7d`) and promotes any cluster observed at least `--min-count` times
  (default `3`) into a first-class `playbook`: a named preferred tool sequence
  plus an expected duration and an expected output shape. Promoted playbooks are
  written to `knowledge/playbooks.json`, and the verb prints the cluster
  signature, the playbook name, and the member entry ids it was built from.
- `kb recall --task '<intent>'` — returns the top-3 matching playbooks for the
  given task intent, each with its confidence score, its preferred tool
  sequence, expected duration, and expected output shape.
- `kb promote <id>` / `kb demote <id>` — manual confidence adjustment for a
  single entry, keyed by the given entry id; `promote` raises its confidence and
  `demote` lowers it.
- `kb stats` — prints knowledge-base health metrics: the entry count, coverage
  by intent, the stale entries older than `30d`, and the playbook count with the
  number of playbooks promoted per signature.

`kb search` is wired into the planner: before task execution, the planner runs
the query over the task text and injects the retrieved entries into the prompt as
a `proven procedure` block. Each injection is logged with the entry id, so the
coverage by intent reported by `kb stats` is measurable.

`kb recall` is wired into the task dispatcher: before a task is handed to the
planner, the dispatcher calls the same matching logic as `kb recall --task` with
the task intent and, when a playbook matches, injects it into the planner prompt
as a `playbook` block carrying the playbook name, preferred tool sequence,
expected duration, and expected output shape. The injection is logged with the
playbook name and its confidence score.

The group is also documented in the README, listing every verb above with its
flags and the `base.jsonl` and `knowledge/playbooks.json` backing stores.