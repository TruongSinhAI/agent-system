```python
#!/usr/bin/env python3
"""
kb-mine -- mine task traces for knowledge-base candidates.

Usage:
    kb-mine mine [--days 30] [--min-count 3] [--format json|md] [--write]

Scans task traces, groups them by `task_signature`, and reports:

  (a) top recurring task patterns  -- count, median/p95 latency, success mix
  (b) friction patterns            -- one signature with >= 2 distinct
                                      failure/degradation reasons
                                      (candidate for a dedicated tool or a
                                      prompt fix)
  (c) dead patterns                -- signatures that succeeded once and
                                      never recurred (candidate for deletion
                                      or automation)

With `--write`, every qualifying pattern is materialised as a knowledge base
entry carrying the fastest *verified* strategy for that signature.

Every run appends a one-line summary to `logs/kb_mine_report.log` so the
trend stays trackable; `--install-cron` wires the run into a nightly cron.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DEFAULT_TRACE_GLOBS = (
    "traces/*.jsonl",
    "traces/*.json",
    "logs/traces/*.jsonl",
)
DEFAULT_KB_DIR = "kb/entries"
DEFAULT_LOG_PATH = "logs/kb_mine_report.log"
DEFAULT_DAYS = 30
DEFAULT_MIN_COUNT = 3
FRICTION_MIN_REASONS = 2          # distinct failure/degradation reasons
DEAD_SUCCESS_COUNT = 1            # "succeeded exactly once"
DEAD_IDLE_DAYS = 3                # ... and has been idle for this long
CRON_HOUR = 2
CRON_MINUTE = 30
CRON_TAG = "# kb-mine nightly"

OK_STATUSES = {"ok", "success", "succeeded", "pass", "passed",