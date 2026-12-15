kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to author, curate, retrieve from and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner, the task
executor and the daily report. The group is registered as a subparser on the
root parser in cli/main.py, so every verb is reachable as
`python -m cli.main kb <verb>` (and equivalently as `agent kb <verb>`); each
verb inherits the shared `--json` / `--quiet` output flags from the root parser.

The group is first-class rather than a set of loose helpers: retrieval
(`kb search`, `kb inject`), inspection (`kb list`, `kb stats`), authoring
(`kb add`), measurement (`kb stats`), curation (`kb promote`, `kb decay`,
`kb prune`), exchange (`kb export`) and the distillation pipeline itself all
live behind this one parser. Records accumulated by the distiller are clustered
by intent and promoted into reusable playbooks by `kb distill`, held for human
sign-off in `kb review` and moved into the active base one candidate at a time
by `kb promote`, previewable with `kb recall`, cleaned up by `kb decay` and
`kb prune`, and summarised — including coverage — by `kb stats`. `kb distill`
is wired into the nightly cron alongside the daily report job
(`python -m cli.main kb distill --window 7d --min-support 3`), so candidate
playbooks accumulate between manual review passes and the coverage figure in
`kb stats` is fresh every morning. `kb stats` is wired into the same nightly
cron (`python -m cli.main kb stats --flag-below 0.5 --stale-days 30
--quiet`): the run writes the health report to the daily report directory and
flags every entry whose confidence has decayed below 0.5, or that has gone
unused for 30 days, for review by a human before the next distillation pass.

The four verbs that cover the day-to-day knowledge workflow are:

- `kb search <query> [--top-k 5]` — hybrid retrieval that blends a BM25-style
  keyword match with an optional semantic embedding match over the entry text
  and tags in knowledge/entries.jsonl, returns the top `--top-k` (default 5)
  precedent records, and prints each ranked entry with its combined similarity
  score, its tags and its `access_count`, so a caller can judge relevance
  before citing a precedent.
- `kb add --text "..." --tags a,b` — manual entry point for a rule a human
  wrote by hand; the text is embedded, the comma-separated tag list is
  normalised and stored, `access_count` starts at 0 and the entry is marked
  `origin: manual` so it is never re-harvested by `kb distill`.
- `kb promote <task_id>` — graduates a raw auto-captured record (the kind the
  distiller leaves in the candidate pool after `kb review`) into a curated rule,
  after human review, by copying it into the active base, stamping it
  `origin: curated`, attaching the reviewer and the review timestamp, and
  removing the candidate so it cannot be promoted twice.
- `kb stats` — reports the entry count, the tag distribution, the top-retrieved
  entries by `access_count`, the hit rate (retrievals that returned at least
  one precedent over total retrievals) and staleness (entries unused for more
  than the `--stale-days` window).

`kb search` is wired into the task executor: before execution, the executor
runs the same hybrid retrieval against the task description and injects the
top-3 matching entries into the system prompt as a `Relevant prior context`
block, and logs the entry IDs that were actually injected into the task record
so the hit rate becomes measurable rather than inferred.

`kb stats` output is wired into the daily summary report: the report builder
invokes the same stats routine and embeds the entry count, tag distribution,
top-retrieved entries, hit rate and staleness figures in its knowledge-base
section, so the daily summary carries the coverage and utilization figures
without a separate run.

Every entry carries an `access_count` field, incremented on each retrieval hit
(whether the hit came from `kb search`, `kb recall`, `kb inject`, the task
executor's `Relevant prior context` injection or the planner's injection pass).
`hit_count` is retained as a deprecated alias for `access_count` so existing
reports keep working;