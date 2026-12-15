```python
"""
agent/insights.py
=================

`agent insights` — ranked operational report over the task ledger.

Produces five sections:
  1. Top task signatures by volume
  2. Slowest and most expensive task types
  3. Tasks that retried (retry_count > 0) yet still reported success
  4. Knowledge-base coverage ratio (matched vs. novel tasks)
  5. Week-over-week deltas

Output is a terminal table by default; pass ``--json`` for scripting.
Also wired into ``agent daily-summary`` so it can be scheduled.

Usage:
    agent insights [--window 7d] [--top N] [--json]
    agent daily-summary --with-insights
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

DEFAULT_WINDOW = "7d"
DEFAULT_TOP_N = 10
RETRY_SUCCESS_STATUSES = {"success", "succeeded", "ok", "completed"}

KB_MATCH_THRESHOLD = 0.82  # similarity score above which a task is "covered"

# --------------------------------------------------------------------------- #
# Window parsing
# --------------------------------------------------------------------------- #

_WINDOW_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


def parse_window(spec: str) -> timedelta:
    """Parse a window spec like ``7d``, ``24h``, ``90m``, ``2w``, or a bare day count."""
    if not spec:
        raise ValueError("empty window spec")
    m = _WINDOW_RE.match(spec)
    if m:
        value = float(m.group(1