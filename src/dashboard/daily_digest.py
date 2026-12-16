#!/usr/bin/env python3
"""
report daily -- daily operations digest + dashboard widget.

Renders, for a single day (default: yesterday, or today with --today):

  * tasks completed, with a 7-day sparkline
  * p50 / p95 task latency
  * cost per task
  * retry rate
  * quality-score distribution histogram
  * near-miss count
  * knowledge-base growth (new / promoted / pruned)
  * top 5 most-repeated task intents      -> automation candidates
  * top 5 tasks by cumulative time spent  -> dedicated-agent / cache candidates

Output is a terminal table plus a standalone HTML digest written to
``reports/digest-YYYY-MM-DD.html``.

``--schedule`` installs (or inspects / removes) a crontab entry so the
digest is generated and delivered every day.

``report digest`` emits the machine-readable daily digest (markdown or
JSON) containing task volume with a 7-day trend, latency p50/p95/p99,
token cost per task and total, top-10 recurring intents, the verified /
unverified split, KB entries added/merged today, and a
``compounding_index`` = (tasks that retrieved a KB match) / (total tasks).
It is scheduled for 23:59 daily and appends each run to
``reports/digest.log``.

``report digest --html`` (default renderer) writes a five-panel HTML
widget to ``reports/digest-YYYY-MM-DD.html``:

  1. volume + success / unverified / failed split
  2. p50 / p95 duration and token cost per task-type signature
  3. top 5 signatures by KB hit rate
  4. "blind spot" list -- the 10 most frequent signatures with zero KB entries
  5. week-over-week delta table

and prints a 5-line summary to stdout.  ``--schedule`` installs the same
23:59 crontab entry.

``report digest --date today`` renders a four-panel markdown report:

  1. throughput and success rate, with a 7-day trend sparkline
  2. latency p50 / p95 and cost per task, with regression flags
  3. knowledge-base growth -- new entries, top recurring intents and
     playbook promotion hit rate
  4. a health banner that shows a warning when failures have been 0 for
     7+ days, until the canary has confirmed the failure path

The report is written to ``reports/digest/<date>.md`` and a one-line
summary is appended to ``reports/history.log`` for trend tracking.

``report digest --md`` (the cron-scheduled generator) writes the
operations digest to ``reports/YYYY-MM-DD.md`` containing:

  1. an hourly throughput sparkline (tasks per hour, 00..23)
  2. a task-type breakdown table -- count, p50 / p95 latency and token
     cost per type
  3. the verified vs. unverified success split
  4. the knowledge-base growth curve and the top-retrieved rules
  5. the top 5 most expensive task types by tokens-per-outcome
  6. an auto-generated "candidates for automation" section listing every
     task_type with count >= 20/day and p95 latency above the global
     median

A 5-line summary is printed to stdout and the same summary line is
appended to the digest file.  ``--schedule`` installs the 23:59 crontab
entry that regenerates it nightly.

The same digest is exposed as a standalone dashboard module so it can be
run directly::

    python -m src.dashboard.daily_digest --format md

which prints a markdown table (volume trend sparkline, verified vs
unverified success rate, p50/p95 duration, retry-count distribution,
top 5 slowest and most-retried task types, KB entries
added / retired / hit-count, and a "blind spots" section listing task
types with no acceptance criteria defined) followed by the equivalent
JSON payload.  ``--format json`` emits only the JSON payload;
``--format both`` (the default) emits the markdown table and then the
JSON payload under a fenced block.

Usage
-----
    report daily                         # terminal table for yesterday
    report daily --today --html          # + write HTML digest
    report daily --out reports/ --open
    report daily --widget                # compact dashboard widget only
    report daily --schedule "0 7 * * *"  # install cron job
    report daily --schedule-status
    report daily --schedule-remove

    report digest                        # markdown digest for yesterday
    report digest --format json          # JSON digest on stdout
    report digest --today --out reports/ # write file + append to log
    report digest --html                 # five-panel HTML widget
    report digest --md                   # reports/YYYY-MM-DD.md digest
    report digest --date today           # four-panel markdown report
    report digest --schedule             # install 23:59 cron job
    report digest --schedule-status
    report digest --schedule-remove

    python -m src.dashboard.daily_digest --format md
    python -m src.dashboard.daily_digest --format json --day 2024-05-01

Data is read from JSONL event files (``$AGENT_HOME/data/*.jsonl`` by
default).  See ``EventStore`` for the expected record schema; a
``--demo`` flag generates synthetic data so the renderer can be exercised
without a live store.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import statistics
import subprocess
import sys
import textwrap
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

APP = "report"
CRON_MARKER = "# agent-daily-report"
SPARK_RAMP = " \u2581\u2582\u2583\u2584\u2585\u