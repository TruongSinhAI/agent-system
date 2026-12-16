```python
"""Learning Loop dashboard widget.

Renders four panels derived from the agent's own telemetry:

  1. KB growth sparkline      -- knowledge entries added per day, last 30 days
  2. Top retrieved patterns   -- 5 most-hit patterns, with hit counts + last used
  3. Soft-failure rate        -- by task_type, horizontal bar chart
  4. Untouched knowledge      -- curated entries with zero retrievals in 14 days

Exposed as:  dashboard --widget kb
Included in: daily digest email (see build_digest_section / DIGEST_WIDGETS).
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(os.environ.get("LEARNING_LOOP_ROOT", Path.cwd()))
EVENTS_PATH = REPO_ROOT / "metrics" / "events.jsonl"
KB_PATH = REPO_ROOT / "knowledge" / "base.jsonl"

GROWTH_WINDOW_DAYS = 30
UNTOUCHED_WINDOW_DAYS = 14
TOP_PATTERNS = 5
BAR_WIDTH = 32
SPARKLINE_RAMP = " .:-=+*#%@"

SMTP_HOST = os.environ.get("SMTP_HOST", "localhost")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
DIGEST_TO = [a.strip() for a in os.environ.get("DIGEST_TO", "team@example.com").split(",") if a.strip()]
DIGEST_FROM = os.environ.get("DIGEST_FROM", "learning-loop@example.com")

WIDGET_NAME = "kb"
DIGEST_WIDGETS: Tuple[str, ...] = ("kb",)


# --------------------------------------------------------------------------- #
# Data model helpers
# --------------------------------------------------------------------------- #

def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                print(f"[kb] skipping malformed line {lineno} in {path}", file=sys.stderr)
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def _day(dt: datetime) -> str:
    return dt.date().isoformat()


# --------------------------------------------------------------------------- #
# Panel 1 -- KB growth sparkline
# --------------------------------------------------------------------------- #

def kb_growth_series(events: Sequence[Dict[str, Any]],
                     today: Optional[datetime] = None) -> List[Tuple[str, int]]:
    """Entries added to the knowledge base per day for the last 30 days."""
    today = today or datetime.now(timezone.utc)
    start = (today - timedelta(days=GROWTH_WINDOW_DAYS - 1)).date()
    buckets: Dict[str, int] = {
        (start + timedelta(days=i)).isoformat(): 0 for i in range(GROWTH_WINDOW_DAYS)
    }
    for row in events:
        if row.get("event") not in ("kb_entry_created", "kb_entry_added", "kb_write"):
            continue
        ts = _parse_ts(row.get("ts") or row.get("timestamp"))
        if ts is None or ts.date() < start:
            continue
        buckets[_day(ts)] += 1
    return sorted(buckets.items())


def sparkline(counts: Sequence[int]) -> str:
    if not counts:
        return ""
    peak = max(counts) or 1
    return "".join(SPARKLINE_RAMP[min(len(SPARKLINE_RAMP) - 1, int(c / peak * (len(SPARKLINE_RAMP) - 1)))]
                   for c in counts)


# --------------------------------------------------------------------------- #
# Panel 2 -- top retrieved patterns
# --------------------------------------------------------------------------- #

@dataclass
class PatternStat:
    pattern_id: str
    hits: int = 0
    last_used: Optional[datetime] = None


def top_patterns(events: Sequence[Dict[str, Any]], limit: int = TOP_PATTERNS) -> List[PatternStat]:
    stats: Dict[str, PatternStat] = defaultdict(lambda: PatternStat(pattern_id=""))
    for row in events:
        if row.get("event") not in ("pattern_retrieved", "retrieval", "kb_retrieved"):
            continue
        pid = row.get("pattern_id") or row.get("pattern") or row.get("id")
        if not pid:
            continue
        stat = stats[str(pid)]
        stat.pattern_id = str(pid)
        stat.hits += 1
        ts = _parse_ts(row.get("ts") or row.get("timestamp"))
        if ts and (stat.last_used is None or ts > stat.last_used):
            stat.last_used = ts
    ranked = sorted(stats.values(), key=lambda s: (-s.hits, s.pattern_id))
    return ranked[:limit]


# --------------------------------------------------------------------------- #
# Panel 3 -- soft-failure rate by task_type
# --------------------------------------------------------------------------- #

@dataclass
class TaskRate:
    task_type: str
    soft_failures: int = 0
    total: int = 0

    @property
    def rate(self) -> float:
        return (self.soft_failures / self.total) if self.total else 0.0


def soft_failure_rates(events: Sequence[Dict[str, Any]]) -> List[TaskRate]:
    totals: Dict[str, TaskRate] = defaultdict(lambda: TaskRate(task_type=""))
    for row in events:
        task_type = row.get("task_type") or "unknown"
        event = row.get("event") or ""
        if event not in ("task_completed", "task_result", "task_finished"):
            continue
        rec = totals[task_type]
        rec.task_type = str(task_type)
        rec.total += 1
        if row.get("soft_failure") or event == "soft_failure":
            rec.soft_failures += 1
    return sorted(totals.values(), key=lambda r: (-r.rate, r.task_type))


def horizontal_bar(rate: float, width: int = BAR_WIDTH) -> str:
    filled = int(round(rate * width))
    return "#" * filled + "." * max(0, width - filled)


# --------------------------------------------------------------------------- #
# Panel 4 -- untouched knowledge
# --------------------------------------------------------------------------- #

def untouched_knowledge(events: Sequence[Dict[str, Any]],
                        kb: Sequence[Dict[str, Any]],
                        days: int = UNTOUCHED_WINDOW_DAYS,
                        now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    last_retrieved: Dict[str, datetime] = {}
    for row in events:
        if row.get("event") not in ("pattern_retrieved", "retrieval", "kb_retrieved"):
            continue
        pid = row.get("pattern_id") or row.get("pattern") or row.get("id")
        if not pid:
            continue
        ts = _parse_ts(row.get("ts") or row.get("timestamp"))