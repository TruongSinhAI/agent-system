#!/usr/bin/env python3
"""health — operational dashboard for the task runner.

Four panels, all of which stay meaningful at a 100% success rate (none of them
depend on failures existing):

  1. LATENCY      p50 / p95 / p99 per task_type, plus a 7-day sparkline of the
                  daily p95 for that type.
  2. NEAR-MISS    tasks that succeeded only after a retry, a fallback, or a
                  timeout extension (the "survived by a hair" count).
  3. KB COVERAGE  % of today's tasks that matched an existing knowledge entry.
  4. VOLUME MIX   per-task-type share of today's task volume.

Usage:
    health                            # terminal table
    health --json                     # one JSON object on stdout
    health --json --out metrics/history.jsonl   # append the same record
    health --window 30                # widen the latency window (days)
    health --tasks path/to/tasks.jsonl

Cron capture:
    17 * * * * cd /srv/agent && ./health --json >> metrics/history.jsonl
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

SCHEMA = "health/1"
SPARK = "▁▂▃▄▅▆▇█"
DEFAULT_TASKS = os.environ.get("HEALTH_TASKS", "metrics/tasks.jsonl")
DEFAULT_OUT = os.environ.get("HEALTH_HISTORY", "metrics/history.jsonl")

SUCCESS_STATES = {"success", "succeeded", "ok", "done", "completed", "complete"}
FAILURE_STATES = {"failure", "failed", "error", "timeout", "aborted", "cancelled"}


# --------------------------------------------------------------------------
# record normalisation
# --------------------------------------------------------------------------
def _pick(rec: Dict[str, Any], *names: str, default: Any = None) -> Any:
    for n in names:
        if n in rec and rec[n] is not None:
            return rec[n]
    return default


def _as_bool(v: Any) -> bool:
    if isinstance(v,