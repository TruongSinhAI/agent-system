"""system distill — periodic knowledge distillation over the task log.

Reads the task log, groups tasks by (task_type, tool_sequence, outcome),
emits candidate knowledge entries for any pattern occurring >= 3 times,
dedupes against the existing store.jsonl by embedding similarity
(> 0.88 => merge, incrementing hit_count), and writes an append-only diff.

Scheduled as a daily cron at 02:00.

    system distill [--since 7d] [--dry-run]
    system distill --stats

    system distill [--window 7d] [--min-count 3] [--dry-run]
    system distill --rollback

The `distill` command is the promotion front-end: it reads task logs,
groups traces by intent cluster, promotes any pattern seen >= 3 times with
100% success into a KB candidate, dedupes against existing entries by
embedding cosine similarity > 0.92, and assigns
confidence = min(1.0, support / 20).

    distill --window 7d --min-support 3 \
            --output knowledge/base.jsonl --dry-run
    distill --prune --stale-days 60

Registered with the scheduler as a nightly job (03:30).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

LOG_PATH = Path(os.environ.get("TASK_LOG", "var/task_log.jsonl"))
STORE_PATH = Path(os.environ.get("KNOWLEDGE_STORE", "var/store.jsonl"))
DIFF_PATH = Path(os.environ.get("DISTILL_DIFF", "var/distill_diff.jsonl"))
STATS_PATH = Path(os.environ.get("DISTILL_STATS", "var/distill_stats.json"))

# promotion target + rollback journal for the `distill` command
BASE_PATH = Path(os.environ.get("KNOWLEDGE_BASE", "knowledge/base.jsonl"))
BATCH_PATH = Path(os.environ.get("DISTILL_BATCH", "var/distill_batch.json"))

MIN_PATTERN_COUNT = 3
MERGE_THRESHOLD = 0.88
DEFAULT_SINCE = "7d"
DEFAULT_WINDOW = "7d"
CRON_SCHEDULE = "0 2 * * *"  # daily at 02:00

# `distill` promotion knobs
MIN_SUPPORT = 3
PROMOTE_THRESHOLD = 0.92
CONFIDENCE_DIVISOR = 20.0
DEFAULT_STALE_DAYS = 60
NIGHTLY_SCHEDULE = "30 3 * * *"  # nightly distill job

DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


# --------------------------------------------------------------------------- #
# time parsing
# --------------------------------------------------------------------------- #
def parse_since(value: str, now: datetime | None = None) -> datetime:
    """Parse a relative duration such as '7d', '12h', '30m' into a cutoff."""
    now = now or datetime.now(timezone.utc)
    value = value.strip().lower()
    if not value:
        return now - timedelta(days=7)
    unit = value[-1]
    if unit not in DURATION_UNITS:
        raise ValueError(f"unknown duration unit in --since {value!r}")
    try:
        amount = int(value[:-1])
    except ValueError:
        raise ValueError(f"bad --since value {value!r}") from None
    return now - timedelta(seconds=amount * DURATION_UNITS[unit])


def parse_days(value: str) -> int:
    """Parse a duration into whole days (used by --stale-days)."""
    seconds = parse_since(value).total_seconds()
    return max(1, int(seconds // 86400))


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TaskRecord:
    task_type: str
    tool_sequence: tuple[str, ...]
    outcome: str
    ts: datetime
    raw: dict = field(default_factory=dict, compare=False)

    @property
    def key(self) -> tuple[str, tuple[str, ...], str]:
        return (self.task_type, self.tool_sequence, self.outcome)


@dataclass
class Candidate:
    task_type: str
    tool_sequence: tuple[str, ...]
    outcome: str
    count: int
    example: dict


@dataclass
class KBEntry:
    """A promoted knowledge-base candidate."""

    intent: str
    tool_sequence: tuple[str, ...]
    support: int
    successes: int
    confidence: float
    vector: list[float]
    last_used: datetime
    use_count: int = 0
    demoted: bool = False

    def as_dict(self) -> dict:
        return {
            "intent": self.intent,
            "tools": list(self.tool_sequence),
            "support": self.support,
            "successes": self.successes,
            "confidence": round(self.confidence, 4),
            "use_count": self.use_count,
            "demoted": self.demoted,
            "last_used": self.last_used.isoformat(),
        }


@dataclass
class RunStats:
    started_at: str
    since: str
    dry_run: bool
    patterns_seen: int = 0
    candidates: int = 0
    added: int = 0
    merged: int = 0
    pruned: int = 0
    skipped: int = 0

    def as_dict(self) -> dict:
        return {
            "started_at": self.started_at,
            "since": self.since,
            "dry_run": self.dry_run,
            "patterns_seen": self.patterns_seen,
            "candidates": self.candidates,
            "added": self.added,
            "merged": self.merged,
            "pruned": self.pruned,
            "skipped": self.skipped,
        }


# --------------------------------------------------------------------------- #
# io helpers
# --------------------------------------------------------------------------- #
def read_jsonl(path: Path) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                print(f"warn: {path}:{lineno} unparseable, skipped", file=sys.stderr)


def append_jsonl(path: Path, rows: Iterable[dict], dry_run: bool) -> None:
    rows = list(rows)
    if dry_run or not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf