"""agent.retro — daily retrospective digest.

Implements the `agent retro` CLI command:

    agent retro [--days 7] [--format md|json]

Aggregates the agent's task logs into a daily digest containing:

  1. task count and success rate
  2. p50 / p95 latency and token spend per task type
  3. top 10 most-repeated tool-call sequences (candidate macros)
  4. tasks that succeeded but took >2x median time (silent inefficiencies)
  5. three suggested automations derived from the repeated sequences

Output is rendered as Markdown (default) or JSON and appended to
`reports/retro/YYYY-MM-DD.md`.  The command is wired to run automatically
every day at 23:00 via cron (`agent retro --install-cron`, or
`python -m agent.retro --install-cron`).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_DAYS = 7
DEFAULT_FORMAT = "md"
TOP_SEQUENCES = 10
MAX_SEQUENCE_LEN = 4
MIN_SEQUENCE_LEN = 2
INEFFICIENCY_FACTOR = 2.0
MIN_SEQUENCE_OCCURRENCES = 2
NUM_AUTOMATIONS = 3

REPORT_DIR = Path("reports") / "retro"
LOG_DIRS = (Path("logs") / "tasks", Path("logs"), Path("var") / "log" / "tasks")
LOG_FILES = ("tasks.jsonl", "task_log.jsonl", "tasks.log", "agent.jsonl")

CRON_SCHEDULE = "0 23 * * *"          # every day at 23:00
CRON_MARKER = "# agent:retro-daily"   # idempotency marker for the crontab entry


# --------------------------------------------------------------------------- #
# Small numeric helpers
# --------------------------------------------------------------------------- #

def percentile(values: Sequence[float], q: float