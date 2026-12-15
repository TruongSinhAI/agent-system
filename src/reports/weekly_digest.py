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

Usage:
    python scripts/weekly_digest.py                 # digest current week
    python scripts/weekly_digest.py --week 2024-W07 # digest a specific week
    python scripts/weekly_digest.py --dry-run       # print