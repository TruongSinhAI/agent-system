#!/usr/bin/env python3
"""agent-ops: operational dashboard for the agent loop.

Widget: `dashboard show --widget quality`

Reports, over a rolling 7/30-day window:

  * mean / median task duration
  * mean tool calls per task
  * mean tokens per successful task
  * retry-and-recover count (tasks needing >1 attempt but ultimately succeeding)
  * user-correction rate (tasks followed within 5 minutes by a corrective
    task on the same target)
  * silent_failure_risk = correction_rate * 0.6 + retry_rate * 0.4

Rendered as a table plus a 30-day sparkline per metric, or as JSON with
`--json` for scripting.  Every render persists a daily snapshot to
`data/metrics/daily_snapshots.jsonl` so trends survive log rotation.

Event source: `data/logs/*.jsonl` (JSON lines).  Recognised event shapes:

  {"ts": "...", "type": "task_start", "task_id": "...", "target": "...",
   "attempt": 1, "kind": "normal"|"correction", "trigger": "user"}
  {"ts": "...", "type": "tool_call",  "task_id": "...", "tool": "..."}
  {"ts": "...", "type": "token_usage","task_id": "...", "tokens": 1234}
  {"ts": "...", "type": "task_end",   "task_id": "...",
   "status": "success"|"failure", "attempts": 2}

Missing fields are tolerated; unknown event types are ignored.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DATA_DIR = Path(os.environ.get("AGENT_OPS_DATA", "data"))
LOG_DIR = DATA_DIR / "logs"
METRICS_DIR = DATA_DIR / "metrics"
SNAPSHOT_PATH = METRICS_DIR / "daily_snapshots.jsonl"

CORRECTION_WINDOW_S =