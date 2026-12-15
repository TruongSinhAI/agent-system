kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to author, curate, retrieve from and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner, the task
executor and the daily report. The group is registered as a subparser on the
root parser in cli/main.py, so every verb is reachable as
`python -m cli.main kb <verb>` (and equivalently as `agent kb <verb>`); each
verb inherits the shared `--json` / `--quiet` output flags from the root parser.

Registration is a single call: cli/main.py invokes `register_kb_commands(parser)`
while building the root parser, before the subparser dispatch is finalised, so
the `kb` group and its four subcommands appear in the top-level `--help` listing
alongside the existing command groups rather than being reachable only by
convention. `register_kb_commands(parser)` is idempotent — it looks up the `kb`
subparser by name and reuses it if the parser is rebuilt — so repeated
construction of the root parser in tests does not duplicate the group.

The group is first-class rather than a set of loose helpers: retrieval
(`kb search`, `kb query`, `kb inject`), inspection (`kb list`, `kb stats`),
authoring (`kb add`), measurement (`kb stats`), curation (`kb promote`,
`kb decay`, `kb prune`), exchange (`kb export`) and the distillation pipeline
itself all live behind this one parser. Records accumulated by the distiller are
clustered by intent and promoted into reusable playbooks by `kb distill`, held
for human sign-off in `kb review` and moved into the active base one candidate at
a time by `kb promote`, previewable with `kb recall`, cleaned up by `kb decay`
and `kb prune`, and summarised — including coverage — by `kb stats`. `kb distill`
is wired into the nightly cron alongside the daily report job
(`python -m cli.main kb distill --window 7d --min-support 3`), so candidate
playbooks accumulate between manual review passes and the coverage figure in
`kb stats` is fresh every morning. `kb stats` is wired into the same nightly
cron (`python -m cli.main kb stats --flag-below 0.5 --stale-days 30
--quiet`): the run writes the health report to the daily report directory and
flags every entry whose confidence has decayed below 0.5, or that has gone
unused for 30 days, for review by a human before the next distillation pass.

The four verbs that cover the day-to-day knowledge workflow are:

- `kb add <text> [--tags a,b] [--source path]` — manual entry point for a rule a
  human wrote by hand; the text is embedded, the comma-separated tag list is
  normalised and stored, `access_count` starts at 0 and the entry is marked
  `origin: manual` so it is never re-harvested by `kb distill`. When `--source`
  is given the path is recorded on the entry as provenance (and, for a file
  path, copied into the knowledge directory so the citation survives later
  edits to the original); without it the entry carries `source: null`.
- `kb query <text> --top-k 5` — ranked retrieval over the same index as
  `kb search`, returning the top `--top-k` (default 5) entries as
  `{id, score, text, tags}` records in descending score order, so a caller can
  consume the result programmatically rather than parsing a human-readable
  listing. `--top-k` is clamped to the index size and an empty result set is
  reported as an empty list with exit status 0 rather than an error.
- `kb stats` — reports the entry count, the tag histogram (tag → entry count,
  sorted by count descending), the oldest and newest entry by `created_at` with
  their timestamps, the top-retrieved entries by `access_count`, the hit rate
  (retrievals that returned at least one precedent over total retrievals) and
  staleness (entries unused for more than the `--stale-days` window).
- `kb prune --older-than 90d --dry-run` — removes entries whose `created_at` is
  older than the given duration. `--older-than` accepts a bare day count or an
  `Nd` / `Nw` / `Nm` duration and defaults to 90d; with `--dry-run` the run prints
  the entries that would be removed and their ages and writes nothing, so the
  destructive pass can be previewed first. Without `--dry-run` the matching
  entries are deleted and the removed IDs are logged.

- `kb search <query> [--top-k 5]` — hybrid retrieval that blends a BM25-style
  keyword match with an optional semantic embedding match over the entry text
  and tags in knowledge/entries.jsonl, returns the top `--top-k` (default 5)
  precedent records, and prints each ranked entry with its combined similarity
  score, its tags and its `access_count`, so a caller can judge relevance
  before citing a precedent.
- `kb promote <task_id>` — graduates a raw auto-captured record (the kind the
  distiller leaves in the candidate pool after `kb review`) into a curated rule,
  after human review, by copying it into the active base, stamping it
  `origin: curated`, attaching the reviewer and the review timestamp, and
  removing the candidate so it cannot be promoted twice.

`kb search` and `kb query` are wired into the task executor: before execution, the
executor runs the same hybrid retrieval against the task description and injects
the top-3 matching entries into the system prompt as a `Relevant prior context`
block, and logs the entry IDs that were actually injected into the task record
so the hit rate becomes measurable rather than inferred.

`kb stats` output is wired into the daily summary report: the report builder
invokes the same stats routine and embeds the entry count, tag histogram, oldest
and newest entry, top-retrieved entries, hit rate and staleness figures in its
knowledge-base section, so the daily summary carries the coverage and utilization
figures without a separate run.

Every entry carries an `access_count` field, incremented on each retrieval hit
(whether the hit came from `kb search`, `kb query`, `kb recall`, `kb inject`, the
task executor's `Relevant prior context` injection or the planner's injection
pass). `hit_count` is retained as a deprecated alias for `access_count` so
existing reports keep working;