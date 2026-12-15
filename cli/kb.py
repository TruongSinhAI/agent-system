kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to author, curate, retrieve from and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner and the daily
report. The group is registered as a subparser on the root parser in
cli/main.py, so every verb is reachable as `python -m cli.main kb <verb>`
(and equivalently as `agent kb <verb>`); each verb inherits the shared
`--json` / `--quiet` output flags from the root parser.

The group is first-class rather than a set of loose helpers: retrieval
(`kb search`, `kb inject`), inspection (`kb list`, `kb stats`), measurement
(`kb stats`), curation (`kb promote`, `kb decay`, `kb prune`), exchange
(`kb export`) and the distillation pipeline itself all live behind this one
parser. Records accumulated by the distiller are clustered by intent and
promoted into reusable playbooks by `kb distill`, held for human sign-off in
`kb review` and moved into the active base one candidate at a time by
`kb promote`, previewable with `kb recall`, cleaned up by `kb decay` and
`kb prune`, and summarised — including coverage — by `kb stats`. `kb distill`
is wired into the nightly cron alongside the daily report job
(`python -m cli.main kb distill --window 7d --min-support 3`), so candidate
playbooks accumulate between manual review passes and the coverage figure in
`kb stats` is fresh every morning. `kb stats` is wired into the same nightly
cron (`python -m cli.main kb stats --flag-below 0.5 --stale-days 30
--quiet`): the run writes the health report to the daily report directory and
flags every entry whose confidence has decayed below 0.5, or that has gone
unused for 30 days, for review by a human before the next distillation pass.

Every entry carries an `access_count` field, incremented on each retrieval hit
(whether the hit came from `kb search`, `kb recall`, `kb inject` or the
planner's injection pass). `hit_count` is retained as a deprecated alias for
`access_count` so existing reports keep working; `