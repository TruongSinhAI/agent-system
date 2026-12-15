#!/usr/bin/env python3
"""
weekly_digest.py — weekly operations digest generator.

Emits docs/reports/YYYY-WW.md for the ISO week being digested, containing:

  * task volume and trend vs. the prior week
  * near-miss rate and the top-3 near-miss causes
  * p50 / p95 latency
  * token cost per task
  * KB growth (new entries, promotions, coverage %)
  * a "top 5 repeated task types" table with the winning strategy per type

Also exposes:
  * a cron schedule (Monday 06:00) via `--install-cron` / `--cron-line`
  * a `--dry-run` flag that renders to stdout and writes nothing
  * a dashboard widget slot (`render_widget`) that renders the last four
    weeks as sparklines.

`report weekly` is the operational entry point: it writes the digest to
`reports/YYYY-WW.md` and prints a 10-line summary to stdout.

Usage:
    python scripts/weekly_digest.py                 # digest current week
    python scripts/weekly_digest.py --week 2024-W07 # digest a specific week
    python scripts/weekly_digest.py --dry-run       # print, write nothing
    python scripts/weekly_digest.py --install-cron  # Monday 06:00
    python scripts/weekly_digest.py report weekly   # reports/YYYY-WW.md + summary
    python scripts/weekly_digest.py report weekly --dry-run
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from string import Template
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
REPORTS_DIR = REPO_ROOT / "docs" / "reports"
DIGEST_DIR = REPO_ROOT / "reports"
DATA_DIR = REPO_ROOT / "data"
TASKS_CSV = DATA_DIR / "tasks.csv"
KB_DIR = DATA_DIR / "kb"
KB_INDEX = DATA_DIR / "kb_index.json"
WIDGET_SLOT = REPO_ROOT / "dashboard" / "widgets" / "weekly_digest.slot"

# Cron: Monday 06:00 server time.
CRON_SCHEDULE = "0 6 * * 1"
CRON_COMMAND = f"cd {REPO_ROOT} && {sys.executable} scripts/weekly