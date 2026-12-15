```python
#!/usr/bin/env python3
"""kb — knowledge base CLI.

Bootstrap ingestion pass: seeds an empty knowledge base from three existing
sources.

  1. task records (last 30 days)  -> per-task-type success patterns + median durations
  2. README / docs / CLAUDE.md    -> atomic rules
  3. config files                 -> hardcoded defaults

Entries are written as JSON Lines to ``knowledge/entries.jsonl`` and indexed in
``knowledge/index.sqlite``.

Usage:
    kb seed --dry-run
    kb seed --apply
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

KB_DIR = Path(os.environ.get("KB_DIR", "knowledge"))
ENTRIES_PATH = KB_DIR / "entries.jsonl"
INDEX_PATH = KB_DIR / "index.sqlite"

TASKS_PATH = Path(os.environ.get("KB_TASKS", "tasks.jsonl"))
TASK_WINDOW_DAYS = int(os.environ.get("KB_TASK_WINDOW_DAYS", "30"))

INSTRUCTION_GLOBS = (
    "README*",
    "readme*",
    "CLAUDE.md",
    "claude.md",
    "AGENTS.md",
    "CONTRIBUTING*",
    "docs/**/*.md",
    "docs/**/*.rst",
)

CONFIG_GLOBS = (
    "*.toml",
    "*.yaml",
    "*.yml",
    "*.json",
    ".env",
    ".env.*",
    "config/**/*",
    ".kbrc*",
)

# Keys whose values are treated as hardcoded defaults.
DEFAULT_KEY_RE = re.compile(
    r"(default|fallback|limit|timeout|retry|retries|threshold|max|min|size|"
    r"count|window|interval|path|dir|mode|level|enabled)",
    re.IGNORECASE,
)

# A rule is a single imperative/declarative sentence-like unit.
ATOMIC_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z`*-])|\n{2,}")
BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
FENCE_RE = re.compile(r"^\s*```")
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")

MAX_RULE_LEN = 400
MIN_RULE_LEN = 12


# --------------------------------------------------------------------------
# entry model
# --------------------------------------------------------------------------

@dataclass
class Entry:
    id: str
    kind: str  # 'pattern' | 'rule' | 'default'
    trigger: str
    content: str
    source: str
    created_at: str
    hit_count: int = 0

    def to_json(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "kind": self.kind,
                "trigger": self.trigger,
                "content": self.content,
                "source": self.source,
                "created_at": self.created_at,
                "hit_count": self.hit_count,
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @staticmethod
    def fingerprint(kind: str, trigger: str, content: str) -> str:
        h = hashlib.sha1()
        h.update(kind.encode("utf-8"))
        h.update(b"\x00")
        h.update(trigger.strip().lower().encode("utf-8"))
        h.update(b"\x00")
        h.update(re.sub(r"\s+", " ", content).strip().lower().encode("utf-8"))
        return h.hexdigest()[:16]


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------
# source 1: task records
# --------------------------------------------------------------------------

@dataclass
class TaskBucket:
    total: int = 0
    successes: int = 0
    durations: list[float] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    last_seen: str = ""


def _load_task_records(path: Path, since: datetime) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            ts = rec.get("created_at") or rec.get("timestamp") or rec.get("ts")
            if ts:
                try:
                    dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt < since:
                        continue
                except ValueError:
                    pass
            rec["_lineno"] = lineno
            yield rec


def ingest_tasks(path: Path, window_days: int) -> Iterator[Entry]:
    """Extract per-task-type success patterns and median durations."""
    if not path.exists():
        return
    since = datetime.now(timezone.utc) - timedelta(days=window_days)
    buckets: dict[str, TaskBucket] = {}

    for rec in _load_task_records(path, since):
        ttype = str(rec.get("type") or rec.get("task_type") or "unknown").strip()
        b = buckets.setdefault(ttype, TaskBucket())
        b.total += 1
        status = str(rec.get("status") or rec.get("result") or "").lower()
        if status in {"ok", "success", "succeeded", "done", "pass", "completed"}:
            b.successes += 1
        elif status in {"fail", "failed", "error", "timeout"}:
            msg = str(rec.get("error") or rec.get("message") or "").strip()
            if msg:
                b.failures.append(msg[:160])
        dur = rec.get("duration") or rec.get("duration_ms") or rec.get("elapsed")
        if isinstance(dur, (int, float)) and dur >= 0:
            b.durations.append(float(dur) if (rec.get("duration_ms") or dur > 1000) else float(dur) * 1000)
        ts = str(rec.get("created_at") or "")
        if ts > b.last_seen:
            b.last_seen = ts

    for ttype, b in sorted(buckets.items()):
        if b.total == 0:
            continue
        rate = b.successes / b.total
        parts = [f"task_type={ttype}", f"n={b.total}", f"success_rate={rate:.2f}"]
        if b.durations:
            parts.append(f"median_duration_ms={statistics.median(b.durations):.0f}")
            parts.append(f"p90_duration_ms={sorted(b.durations)[int(len(b.durations) * 0.9) - 1]:.0f}")
        if b.failures:
            top = max(set(b.failures), key=b.failures.count)
            parts.append(f"top_failure={top}")
        trigger = f"task:{ttype}"
        content = (
            f"For tasks of type '{ttype}' over the last {window_days} days: "
            + ", ".join(parts)
            + f". Prefer the observed median duration when estimating; "
            + f"treat '{top}' as the most common failure mode."
            if b