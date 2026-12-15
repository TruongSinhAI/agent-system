#!/usr/bin/env python3
"""
metrics/report.py

`metrics report --window 7d`
`metrics report --window 14d --dashboard metrics/dashboard.html`

Renders the operational dashboard for the task runner. Six panels:

  1. Binary success rate          (legacy panel, retained for continuity)
  2. Latency percentiles          p50 / p95 / p99 per task_type
  3. Retry & recovery             tasks that eventually succeeded after >1 attempt
  4. Throughput histogram         completions bucketed by hour, batch spikes flagged
  5. KB coverage heat strip       knowledge-base coverage per task_type
  6. Operational dashboard        six HTML widgets exported with --dashboard:
                                    a. task volume sparkline (last 14 days)
                                    b. task-type mix as a stacked bar, flagging
                                       whether volume is concentrated in a single
                                       easy category
                                    c. p50 / p95 / p99 latency per task type
                                    d. retry-and-rework rate (second attempt or
                                       manual follow-up)
                                    e. verification coverage gauge (outcome verifier)
                                    f. KB growth curve overlaid with task volume,
                                       showing whether learning keeps pace

Every report run appends a compact snapshot to metrics/history.jsonl so that
week-over-week trends remain comparable. Daily rollups are additionally
persisted to data/metrics_daily.sqlite so trends survive task-log rotation.

Usage:
    metrics report --window 7d
    metrics report --window 24h --format json
    metrics report --window 7d --no-color --quiet
    metrics report --window 14d --dashboard metrics/dashboard.html
    metrics dashboard --days 14 --out metrics/dashboard.html
    metrics rollup --log data/tasks.jsonl --db data/metrics_daily.sqlite
"""

from __future__ import annotations

import argparse
import html as html_mod
import json
import math
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_HISTORY_PATH = Path("metrics/history.jsonl")
