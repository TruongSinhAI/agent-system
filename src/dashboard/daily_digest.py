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

Usage
-----
    report daily                         # terminal table for yesterday
    report daily --today --html          # + write HTML digest
    report daily --out reports/ --open
    report daily --widget                # compact dashboard widget only
    report daily --schedule "0 7 * * *"  # install cron job
    report daily --schedule-status
    report daily --schedule-remove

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
SPARK_RAMP = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
QUALITY_BINS = 10 