kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to author, curate, retrieve from and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the agent bootstrap, the
planner, the task executor and the daily report. The group is registered as a
subparser on the root parser in cli/main.py, so every verb is reachable as
`python -m cli.main kb <verb>` (and equivalently as `agent kb <verb>`); each
verb inherits the shared `--json` / `--quiet` output flags from the root parser.

Registration is a single call: cli/main.py invokes `register_kb_commands(parser)`
while building the root parser, before the subparser dispatch is finalised, so
the `kb` group and its subcommands appear in the top-level `--help` listing
alongside the existing command groups rather than being reachable only by
convention. `register_kb_commands(parser)` is idempotent — it looks up the `kb`
subparser by name and reuses it if the parser is rebuilt — so repeated
construction of the root parser in tests does not duplicate the group.

The group is first-class rather than a set of loose helpers: retrieval
(`kb search`, `kb query`, `kb recall`, `kb inject`), inspection (`kb list`,
`kb stats`), authoring (`kb add`), measurement (`kb stats`), curation
(`kb promote`, `kb decay`, `kb prune`), exchange (`kb export`) and the
distillation pipeline itself all live behind this one parser. Records
accumulated by the distiller are clustered by intent and promoted into reusable
playbooks by `kb distill`, held for human sign-off in `kb review` and moved into
the active base one candidate at a time by `kb promote`, previewable with
`kb recall`, cleaned up by `kb decay` and `kb prune`, and summarised — including
coverage and growth — by `kb stats`. `kb distill` is wired into the nightly cron
alongside the daily report job
(`python -m cli.main kb distill --window 7d --min-support 3`), so candidate
playbooks accumulate between manual review passes and the coverage figure in
`kb stats` is fresh every morning. `kb stats` is wired into the same nightly
cron (`python -m cli.main kb stats --flag-below 0.5 --stale-days 30 --quiet`):
the run writes the health report to the daily report directory and flags every
entry whose confidence has decayed below 0.5, or that has never been retrieved
in 30 days, for review by a human before the next distillation pass.

The verbs that cover the day-to-day knowledge workflow are:

- `kb recall <query> [--k 5]` — prints the top matching KB entries for `<query>`
  with their similarity `score` and their `seen_count`, ordered by score
  descending. `--k` defaults to 5 and is clamped to the index size; an empty
  result set prints a single "no precedent" line and exits 0. `seen_count` is
  the display alias of the stored `access_count` field.
- `kb add <text> --tags a,b` — manual entry point for a rule a human wrote by
  hand; the text is embedded, the comma-separated tag list is normalised and
  stored, `access_count` starts at 0 and the entry is marked `origin: manual` so
  it is never re-harvested by `kb distill`. When `--source` is given the path is
  recorded on the entry as provenance (and, for a file path, copied into the
  knowledge directory so the citation survives later edits to the original);
  without it the entry carries `source: null`.
- `kb stats` — prints the entry count, the growth over the last 7 and 30 days
  (entries created in each window, with the delta against the preceding window),
  the top-10 most-reused entries by `access_count`, and the stale-entry count
  (entries never retrieved in 30 days). It also reports the tag histogram
  (tag → entry count, sorted by count descending), the oldest and newest entry by
  `created_at` with their timestamps, the hit rate (retrievals that returned at
  least one precedent over total retrievals) and staleness over the
  `--stale-days` window, which defaults to 30 and drives the stale-entry count.
- `kb export --format jsonl` — serialises the knowledge base, one JSON object per
  line, with `--format` currently accepting only `jsonl` (any other value is
  rejected with a usage error); the stream is written to stdout, or to
  `--out <path>` when given, so the base can be snapshotted or shipped to another
  machine.
- `kb search <query> [--top-k 5]` — hybrid retrieval that blends a BM25-style
  keyword match with an optional semantic embedding match over the entry text
  and tags in knowledge/entries.jsonl, returns the top `--top-k` (default 5)
  precedent records, and prints each ranked entry with its combined similarity
  score, its tags and its `access_count`, so a caller can judge relevance before
  citing a precedent.
- `kb query <text> --top-k 5` — ranked retrieval over the same index as
  `kb search`, returning the top `--top-k` (default 5) entries as
  `{id, score, text, tags}` records in descending score order, so a caller can
  consume the result programmatically rather than parsing a human-readable
  listing. `--top-k` is clamped to the index size and an empty result set is
  reported as an empty list with exit status 0 rather than an error.
- `kb promote <task_id>` — graduates a raw auto-captured record (the kind the
  distiller leaves in the candidate pool after `kb review`) into a curated rule,
  after human review, by copying it into the active base, stamping it
  `origin: curated`, attaching the reviewer and the review timestamp, and
  removing the candidate so it cannot be promoted twice.
- `kb prune --older-than 90d --dry-run` — removes entries whose `created_at` is
  older than the given duration. `--older-than` accepts a bare day count or an
  `Nd` / `Nw` / `Nm` duration and is rejected as a usage error when it is not a
  positive duration; `--dry-run` lists the entries that would be removed without
  touching the index.

The `kb` subcommand group is registered in the same argparse entrypoint as the
existing command groups, in cli/main.py, and exposes five verbs:

- `kb search <query>` — BM25 scoring over the entries under knowledge/entries/,
  with an optional tag filter, returning the top 5 matches together with each
  entry's `pattern_signature` and `success_count` so a caller can weigh a
  precedent by how often it has actually worked.
- `kb show <id>` — prints one entry in full by id: its text, tags,
  `pattern_signature`, `success_count`, provenance and timestamps.
- `kb promote <id> --confidence 0.9` — marks an entry canonical, stamping the
  given confidence (default 0.9) so the planner prefers it over lower-confidence
  matches when a plan is built.
- `kb prune --stale-days 30 --min-success 3` — archives low-use entries to
  knowledge/archive/: an entry is archived when it has not been retrieved within
  `--stale-days` (default 30) and its `success_count` is below `--min-success`
  (default 3). Archived entries are moved out of knowledge/entries/ rather than

## Scriptable `kb` group: search, add, stats, prune

A second, scripting-oriented `kb` command group is registered in the same main
CLI entrypoint (cli/main.py) alongside the existing command groups, and every
one of its subcommands accepts `--json` so the output can be piped into
`jq`, a cron wrapper or a test assertion without parsing

## `kb` command group: list, search, promote, prune

The `kb` command group is registered on the root parser in cli/main.py and
exposes four subcommands for working the knowledge base directly from the shell:

- `kb list [--kind <kind>] [--limit <n>]` — prints a table of the entries in the
  base, one row per entry, with the entry id, its `kind`, its text truncated to
  a fixed column width, its `success