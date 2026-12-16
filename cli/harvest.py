```python
#!/usr/bin/env python3
"""kb harvest — grow the knowledge base from observed run logs.

Scans run logs from the last N days (default 7), groups tasks by task_type,
and emits one knowledge entry per distinct
(task_type, tool_sequence, duration_bucket) triple that occurred at least
--min-count (default 3) times.  Each emitted entry records the winning action
sequence as the canonical procedure for that task type.

Usage:
    kb harvest [--since 7d] [--min-count 3] [--dry-run] [--limit 50]
    kb harvest --install-cron
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

KB_HOME = Path(os.environ.get("KB_HOME", Path.home() / ".kb"))
RUN_LOG_DIR = Path(os.environ.get("KB_RUN_LOG_DIR", KB_HOME / "runs"))
KB_ENTRIES = KB_HOME / "entries.jsonl"
HARVEST_STATE = KB_HOME / "harvest_state.json"

# ---------------------------------------------------------------------------
# duration bucketing
# ---------------------------------------------------------------------------

DURATION_BUCKETS = [
    ("lt_1m", 0, 60),
    ("1m_5m", 60, 300),
    ("5m_15m", 300, 900),
    ("15m_60m", 900, 3600),
    ("gt_1h", 3600, None),
]


def duration_bucket(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "unknown"
    for name, lo, hi in DURATION_BUCKETS:
        if seconds >= lo and (hi is None or seconds < hi):
            return name
    return "unknown"


# ---------------------------------------------------------------------------
# --since parsing
# ---------------------------------------------------------------------------

_SINCE_RE = re.compile(r"^(\d+)\s*([smhdw])$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_since(value: str) -> timedelta:
    m = _SINCE_RE.match(value.strip())
    if not m:
        raise argparse.ArgumentTypeError(
            f"invalid --since {value!r}; expected e.g. 7d, 24h, 30m, 2w"
        )
    return timedelta(seconds=int(m.group(1)) * _UNIT_SECONDS[m.group(2).lower()])


# ---------------------------------------------------------------------------
# run log records
# ---------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_type: str
    tool_sequence: tuple[str, ...]
    duration: float | None
    ts: datetime
    run_id: str = ""


@dataclass
class Candidate:
    task_type: str
    tool_sequence: tuple[str, ...]
    bucket: str
    count: int = 0
    durations: list[float] = field(default_factory=list)
    run_ids: list[str] = field(default_factory=list)


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def iter_log_files(since: datetime) -> Iterator[Path]:
    if not RUN_LOG_DIR.is_dir():
        return
    for path in sorted(RUN_LOG_DIR.rglob("*.jsonl")):
        try:
            if path.stat().st_mtime >= since.timestamp():
                yield path
        except OSError:
            continue


def read_records(path: Path) -> Iterator[TaskRecord]:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            task_type = rec.get("task_type") or rec.get("kind")
            if not task_type:
                continue
            tools = rec.get("tools") or rec.get("tool_sequence") or rec.get("actions") or []
            if isinstance(tools, str):
                tools = [tools]
            seq = tuple(str(t) for t in tools if t)
            if not seq:
                continue
            ts = _parse_ts(rec.get("ts") or rec.get("timestamp") or rec.get("started_at"))
            if ts is None:
                continue
            dur = rec.get("duration_s")
            if dur is None:
                dur = rec.get("duration_ms")
                if dur is not None:
                    try:
                        dur = float(dur) / 1000.0
                    except (TypeError, ValueError):
                        dur = None
            yield TaskRecord(
                task_type=str(task_type),
                tool_sequence=seq,
                duration=float(dur) if dur is not None else None,
                ts=ts,
                run_id=str(rec.get("run_id") or path.stem),
            )


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------


def aggregate(records: Iterable[TaskRecord], min_count: int) -> list[Candidate]:
    groups: dict[tuple[str, tuple[str, ...], str], Candidate] = {}
    for rec in records:
        key = (rec.task_type, rec.tool_sequence, duration_bucket(rec.duration))
        cand = groups.get(key)
        if cand is None:
            cand = Candidate(rec.task_type, rec.tool_sequence, key[2])
            groups[key] = cand
        cand.count += 1
        if rec.duration is not None:
            cand.durations.append(rec.duration)
        if len(cand.run_ids) < 5:
            cand.run_ids.append(rec.run_id)
    return [c for c in groups.values() if c.count >= min_count]


def canonical_procedure(candidates: list[Candidate], task_type: str) -> Candidate:
    """Winning action sequence for a task type: most frequent, tie-broken by
    shortest median duration."""
    pool = [c for c in candidates if c.task_type == task_type]
    if not pool:
        raise KeyError(task_type)

    def key(c: Candidate):
        med = sorted(c.durations)[len(c.durations) // 2] if c.durations else float("inf")
        return (-c.count, med, c.tool_sequence)

    return sorted(pool, key=key)[0]


# ---------------------------------------------------------------------------
# entry emission
# ---------------------------------------------------------------------------


def build_entry(cand: Candidate, winner: Candidate, now: datetime) -> dict:
    durations = sorted(cand.durations)
    return {
        "kind": "procedure",
        "task_type": cand.task_type,
        "canonical_procedure": list(winner.tool_sequence),
        "tool_sequence": list(cand.tool_sequence),
        "duration_bucket