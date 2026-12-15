"""canary.py — deterministic golden-task regression harness for the model/prompt stack.

Adds a `canary run` CLI command that executes a small (10-15) set of deterministic,
low-cost golden tasks -- one per task type -- against pinned fixtures, asserts the
expected outputs and quality_score thresholds, appends the run to
`data/canary_history.jsonl`, and renders a trend line for the dashboard.

Every run is tagged with the current model version and prompt version so that any
regression is attributable to a specific change. On regression the command exits
non-zero (fails loudly) and posts to the configured alert channel.

Synthetic suite: `DAILY_SUITE` holds 15 fixed synthetic tasks -- one per supported
capability -- each with a deterministic expected-output assertion. Beyond the
quality floor each task additionally asserts:

  * the expected **tool sequence** (ordered, exact),
  * **output schema validity** (required keys + value types),
  * a **latency ceiling** in milliseconds (p95 guard, per task type).

Expected outputs, tool sequences, schemas and latency ceilings live in
`tests/canaries/expected/<task_type>.json` so they can be reviewed/edited without
touching code; the inline `DAILY_SUITE` entries are the fallback when a file is
missing (and a missing file is itself reported as a suite warning).

The suite is executed at 00:00 (cron) and on every deploy hook; results land in
`logs/canary/YYYY-MM-DD.json`. The daily summary reports `canary_pass_rate`
alongside the real production `success_rate` so the two are always read together.

Usage:
    canary run                       # full golden suite
    canary run --task-type summarize # single task type
    canary run --dry-run             # resolve + plan only, no model calls
    canary run --json                # machine-readable summary on stdout
    canary daily                     # run the daily suite + write daily log
    canary report --last 30d         # pass-rate trend line, last 30 days
    canary trend                     # render trend line only (no execution)

Cron / deploy wiring:
    0 0 * * *  cd /srv/app && canary daily >> logs/canary/cron.log 2>&1
   