```python
#!/usr/bin/env python3
"""Operational health report for task runs.

Usage:
    python -m src.observability.health --window 7d

Prints a per-task-category table of:

  * success rate
  * mean / p95 latency
  * retry count
  * token cost per task

and runs a *silent failure* detector that flags tasks which report success but
look like they did nothing:

  E  empty output        (None / "" / whitespace / [] / {} )
  D  too fast            (duration below --min-duration-ms, default 100ms)
  P  placeholder output  (matches one of the placeholder regexes)

Exit status:
    0  no flags tripped
    1  at least one silent-failure flag tripped  (cron friendly)
    2  usage / IO error

The record source is a JSONL file (or directory of JSONL files, or `-` for
stdin).  Override with --source or the OBS_HEALTH_SOURCE env var.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

__all__ = [
    "TaskRecord",
    "CategoryStats",
    "HealthReport",
    "parse_window",
    "load_records",
    "evaluate",
    "render_table",
    "main",
]

DEFAULT_SOURCE = os.environ.get("OBS_HEALTH_SOURCE", "logs/tasks.jsonl")
DEFAULT_MIN_DURATION_MS = 100.0
DEFAULT_MAX_SHOW = 20

PLACEHOLDER_PATTERNS: tuple[str, ...] = (
    r"^\s*$",
    r"^(n/?a|na|none|null|nil|empty|blank|todo|tbd|fix ?me|unknown|unavailable)$",
    r"^(no data|no results?|not available|not found|nothing (?:to|here)|placeholder|stub|dummy|sample|example)$",
    r"^lorem ipsum\b",
    r"^\.{2,}$",
    r"^…+$",
    r"^[-_=~*.]+$",
    r"^<[^>]{0,40}>$",
    r"^\{\s*\}$",
    r"^\[\s*\]$",
    r"^(ok|okay|done|success|finished|completed)$",
)

_TS_KEYS = ("ts", "timestamp", "time", "created_at", "started_at", "at")
_DUR_MS_KEYS = ("duration_ms", "latency_ms", "elapsed_ms", "runtime_ms")
