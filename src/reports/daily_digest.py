```python
#!/usr/bin/env python3
"""
report digest — daily one-page digest command + dashboard widget.

Sections rendered:
  1. Verified success rate + outcome-verifier confidence breakdown
  2. Silent-failure count vs. reported failures
  3. Task-type volume histogram with per-type success rate
  4. New patterns learned today (KB entries crossing a seen_count threshold)
  5. Recurring friction (top-N most-retried / slowest task types + suggested tweaks)
  6. Delta vs. the prior 7-day rolling average

Outputs Markdown to stdout, optional JSON (--json), and auto-appends to
reports/digests/YYYY-MM-DD.md unless --no-write is passed.

Usage:
    report digest [--date YYYY-MM-DD] [--json] [--no-write] [--out PATH]
                  [--threshold N] [--top N] [--rolling N] [--quiet]

Data sources (all optional; missing sources degrade to zeroes):
    data/tasks.jsonl        one JSON object per task execution
    data/kb.jsonl           one JSON object per KB entry (seen_count, first_seen, ...)
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

SCHEMA_VERSION = "1.0"
DIGEST_DIR = Path("reports") / "digests"
APPEND_MARKER = "<!-- report-digest:auto-append -->"

DEFAULT_SEEN_THRESHOLD = 5
DEFAULT_FRICTION_TOP_N = 3
DEFAULT_ROLLING_DAYS = 7

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    ts: datetime
    # outcome verifier verdict: success | failure | unverified | unknown
    verified_status: str = "unknown"
    # confidence reported by the outcome verifier: high | medium | low | none
    confidence: str = "none"
    # what the agent/user reported at completion time
    reported_status: str = "unknown"  # success | failure |