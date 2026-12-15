```python
#!/usr/bin/env python3
"""
report digest — daily one-page digest command + dashboard widget.

Sections rendered:
  1. Task volume + 7-day rolling trend (delta vs. rolling average)
  2. Verified vs. unverified success split (outcome-verifier confidence)
  3. Task duration p50 / p95
  4. Top-N task types by volume (default 5) with per-type success rate
  5. Retry and self-correction counts
  6. KB delta: entries added today + retrievals served
  7. Anomalies: suspiciously perfect metrics, silent-failure spikes,
     and a KB that grew 0 entries for N consecutive days

Outputs Markdown to stdout, optional JSON (--json), and auto-appends to
reports/digests/YYYY-MM-DD.md unless --no-write is passed.

Exit status:
    0  digest rendered, no anomalies
    1  one or more anomalies fired (CI/cron should treat this as a warning)
    2  fatal error (bad --date, unreadable source, ...)

Usage:
    report digest [--date today|YYYY-MM-DD] [--json] [--no-write] [--out PATH]
                  [--top N] [--rolling N] [--quiet] [--allow-anomalies]

Data sources (all optional; missing sources degrade to zeroes):
    data/tasks.jsonl        one JSON object per task execution
    data/kb.jsonl           one JSON object per KB entry (seen_count, ...)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

SCHEMA_VERSION = "1.0"
DIGEST_DIR = Path("reports") / "digests"
APPEND_MARKER = "<!-- report-digest:auto-append -->"

TASKS_PATH = Path("data") / "tasks.jsonl"
KB_PATH = Path("data") / "kb.jsonl"

DEFAULT_TOP_N = 5
DEFAULT_ROLLING_DAYS = 7

# --- anomaly thresholds -----------------------------------------------------
PERFECT_SUCCESS_MIN_TASK