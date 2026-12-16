#!/usr/bin/env python3
"""
weekly_digest.py — weekly operations digest generator.

Writes `reports/digest_YYYY-WW.md` for the ISO week being digested, containing
four sections:

  1. Throughput and latency — task count, completion rate, and the p50/p95
     duration trend versus the prior week.
  2. Harvested success patterns — the top 5 patterns by confidence, each with
     its hit count.
  3. Sample audit — the audited sample, per-check pass/fail, and any checksum
     mismatches.
  4. next_actions — auto-derived from whichever metric is weakest.

Also exposes:
  * a Monday 06:00 cron schedule via `--install-cron` / `--cron-line`
  * a `--dry-run` flag that renders to stdout and writes nothing
  * a one-line summary on stdout for CI capture (see `--summary-only`)

`report weekly` is the operational entry point: it writes the digest to
`metrics/digest-<ISOweek>.md` and prints a one-line summary that is appended
to the ops log. The weekly report aggregates the trailing 7 days (not the ISO
week) and covers:

  * task volume trend (7d vs prior 7d)
  * strict vs hard success rates
  * p50/p95 latency and cost per task_type
  * top 5 slowest and top 5 most expensive task types
  * retry / fallback hotspots
  * knowledge base growth and top retrieved entries
  * an auto-generated `attention` section listing any task_type whose p95
    latency rose more than 25% week-over-week

`report weekly` is also reachable from the existing daily job: pass `--daily`
and the command applies a day-of-week guard, rendering and exiting silently on
any day other than the configured `WEEKLY_REPORT_DOW` (default Monday).

`report weekly --channel` additionally posts the rendered digest to the
configured channel (`WEEKLY_DIGEST_CHANNEL`, e.g. a Slack webhook or topic)
and stores a copy under `reports/` for trend diffing against the previous
week's copy. The copy is named `reports/YYYY-Wnn.md` and is the file the
week-over-week diff reads; posting is skipped (with a warning on stderr) when
no channel is configured, so the local copy is always written first.

`report weekly` also has its own cron entry: `--install-report-cron` /
`--report-cron-line` install a Monday 08:00 job that runs the command with
`--channel` so the digest is both posted and archived. The emitted
`reports/YYYY-Wnn.md` contains:

  * total tasks for the ISO week
  * an `avg_quality` trend sparkline versus the prior weeks
  * p50/p95 duration per top-10 task_type (ranked by volume)
  * retry hotspots — task_types whose retry count exceeded the week's mean
  * estimated token cost for the week, split by task_type
  * the top 5 newly ingested knowledge entries
  * a ranked `improvement candidates` list built from the slowest and most-
    retried task types, each with the reason it was ranked

`digest --week <n>` is the Markdown digest entry point. It writes
`reports/digest-<week>.md` containing:

  * task volume and success rate trend versus the prior week
  * new KB entries added and promoted
  * the top 5 most-reused task signatures with their median duration
  * the 3 slowest signatures
  * a `Suggested automations` section listing any signature whose
    seen_count >= 20 and whose median duration is above the global p75,
    proposing it as a candidate for a dedicated tool or a cached template

and prints the first 5 lines of the rendered digest to stdout. It is also
installable as its own cron entry (Monday 07:00) via `--install-digest-cron`
/ `--digest-cron-line`.

`reports digest --week current` is the scheduled weekly digest. It resolves
`--week current` to the ISO week in progress and writes markdown to
`reports/weekly/` (one file per ISO week, `reports/weekly/ISO-<week>.md`),
containing:

  * task volume and success trend versus the prior week
  * p50/p95 latency and cost for the week
  * the top 5 recurring task types, derived from KB tags
  * 3 suggested prompt or rule changes derived from the highest-frequency
    task types
  * a `knowledge gaps` list of task types with fewer than 3 KB entries

The same content is surfaced as a dashboard widget in
`src/dashboard/widgets/learning_curve.py`, which plots KB entries and task
volume over time alongside the current week's gap list. The scheduled form is
installed with `--install-reports-digest-cron` / `--reports-digest-cron-line`
(Monday 09:00, running `reports digest --week current`).

`report weekly --kb` emits a knowledge-base–oriented markdown digest covering:

  * tasks/day trend versus the prior 7 days
  * strict success rate for the period
  * the top 5 knowledge entries by hit count
  * the count of newly ingested entries versus decayed (demoted/retired) ones
  * task-signature coverage — the percentage of tasks that had at least one kb
    hit
  * a `blind spots` list of task_types with zero kb entries, ordered by volume

Each run appends its rendered digest to `reports/digests/` (one file per week,
`reports/digests/<ISOweek>.md`), so successive weeks are directly comparable;
the week-over-week deltas in the trend sections are computed by diffing the
previously appended file. The scheduled form is installed with
`--install-kb-cron` / `--kb-cron-line` (Monday 10:00, running
`report weekly --kb`), and the same command can be run ad hoc with `--dry-run`
to render to stdout without appending.

`report digest --week <n>` renders the four-panel digest to
`reports/digest-<week>.md` and prints a single-line delta versus the prior
week (e.g. `digest 2024-W08: vol +12%, kb_cov 81% (+4pts)`). The four panels
are:

  1. a task_type volume bar chart for the trailing 7 days
  2. the top 10 knowledge entries by `hits`, each with its mean duration
  3. a soft-failure signal breakdown sourced from `soft_failure.py`
  4. a `knowledge coverage` gauge — the fraction of today's task_types that
     have at least one matching KB entry

The same four panels are rendered by the dashboard widget in
`src/dashboard/widgets/digest_panels.py`, which reads the digest's panel
payload so the widget and the markdown file never diverge. The unattended
form runs at the week boundary and is installed with `--install-report-digest-cron`
/ `--report-digest-cron-line` (Monday 05:30, running `report digest --week
current`); `--week` accepts an ISO week (`2024-W08`) or `current`.

Usage:
    python scripts/weekly_digest.py                 # digest current week
    python scripts/weekly_digest.py --week 2024-W07 # digest a specific week
    python scripts/weekly_digest.py --dry-run       # print
    python scripts/weekly_digest.py report weekly --channel   # post + archive
    python scripts/weekly_digest.py report weekly --kb        # kb digest
    python scripts/weekly_digest.py report digest --week 2024-W08   # 4-panel digest
    python scripts/weekly_digest.py reports digest --week current   # scheduled digest
    python scripts/weekly_digest.py --install-reports-digest-cron   # Monday 09:00
    python scripts/weekly_digest.py --install-report-digest-cron   # Monday 05:30
    python scripts/weekly_digest.py --install-kb-cron             # Monday 10:00