#!/usr/bin/env python3
"""`agent digest` — daily compounding report CLI.

Prints (or writes) a one-screen daily digest covering:
  * task volume and an hour-of-day histogram
  * p50 / p95 / p99 duration
  * token spend and cost estimate
  * top-10 task types by volume
  * a near-miss list (tasks that succeeded but retried, took >2x p95 duration,
    or exceeded the token budget)
  * a "no-signal" banner when failures == 0

The report is written to reports/digest-YYYY-MM-DD.md and can be emitted as
JSON with --format json for piping.  It can also be installed as a daily cron
job with --install-cron (06:00 local time by default); the cron job appends to
reports/digest-YYYY-MM-DD.md and opens a PR whenever p95 duration rises more
than 25% versus the trailing 7-day mean.

Usage:
    agent digest [--since 24h|7d|30d] [--format md|json] [--out DIR]
                 [--stdout-only] [--append] [--install-cron]
                 [--cron-time HH:MM] [--token-budget N]

Weekly operations report (`python -m src.cli.digest --period weekly [--json]`):
    * task volume with a 7-day trend and day-over-day delta
    * success rate and mean quality score
    * top 5 task types by volume and by cost
    * p50 / p95 latency per task type
    * token spend and cost estimate
    * near-miss / degraded count
    * a "knowledge delta" section: new KB entries plus the top 3 most-retrieved
    Output is written to reports/digest-YYYY-WW.md; a 5-line summary is printed
    to stdout (or the full payload with --json).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import mean, median
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

REPORT_DIR = os.environ.get("DIGEST_REPORT_DIR", "reports")