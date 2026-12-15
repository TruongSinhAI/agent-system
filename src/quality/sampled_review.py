"""Quality sampling auditor, review CLI, and trend dashboard widget.

Sampling is deterministic: a task is audited when ``sha256(task_id) % 20 == 0``,
which selects exactly ~5% of completed tasks without storing any sample state.

CLI::

    python quality_audit.py sample
    python quality_audit.py review next
    python quality_audit.py review score --score 4 --note "clean output #formatting"
    python quality_audit.py dashboard
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

KB_PATH = Path(os.environ.get("KB_PATH", "knowledge_base.jsonl"))
REVIEW_QUEUE_PATH = Path(os.environ.get("REVIEW_QUEUE_PATH", "review_queue.jsonl"))

SAMPLE_MODULUS = 20          # 1/20 == 5%
QUALITY_THRESHOLD = 3.0      # below this a task class is flagged
TREND_WINDOW_DAYS = 14
FAILURE_MODES = (
    "formatting",
    "hallucination",
    "incomplete",
    "tool_error",
    "policy",
    "other",
)

_TAG_RE = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# deterministic sampling
# --------------------------------------------------------------------------

def sample_bucket(task_id: