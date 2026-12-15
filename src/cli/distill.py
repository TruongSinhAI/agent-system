"""system distill — periodic knowledge distillation over the task log.

Reads the task log, groups tasks by (task_type, tool_sequence, outcome),
emits candidate knowledge entries for any pattern occurring >= 3 times,
dedupes against the existing store.jsonl by embedding similarity
(> 0.88 => merge, incrementing hit_count), and writes an append-only diff.

Scheduled as a daily cron at 02:00.

    system distill [--since 7d] [--dry-run]
    system distill --stats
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

MIN_PATTERN_COUNT = 3
MERGE_THRESHOLD = 0.88
DEFAULT_SINCE = "7d"
CRON_SCHEDULE = "0 2 * * *"  # daily at 02:00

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
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def write_store(path: Path, entries: list[dict], dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
    tmp.replace(path)


# --------------------------------------------------------------------------- #
# embedding similarity (placeholder backend; swap for a real model)
# --------------------------------------------------------------------------- #
def embed(text: str) -> list[float]:
    vec = [0.0] * 64
    for tok in text.lower().split():
        vec[hash(tok) % 64] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def signature(candidate: Candidate) -> str:
    return " -> ".join(candidate.tool_sequence) + f" [{candidate.outcome}] on {candidate.task_type}"


# --------------------------------------------------------------------------- #
# distillation
# --------------------------------------------------------------------------- #
def load_tasks(since: datetime) -> list[TaskRecord]:
    tasks: list[TaskRecord] = []
    for row in read_jsonl(LOG_PATH):
        try:
            ts = datetime.fromisoformat(row["ts"])
        except (KeyError, ValueError):
            continue
        if ts < since:
            continue
        tasks.append(
            TaskRecord(
                task_type=row.get("task_type", "unknown"),
                tool_sequence=tuple(row.get("tools", [])),
                outcome=row.get("outcome", "unknown"),
                ts=ts,
                raw=row,
            )
        )
    return tasks


def group(tasks: list[TaskRecord]) -> list[Candidate]:
    buckets: dict[tuple, list[TaskRecord]] = defaultdict(list)
    for task in tasks:
        buckets[task.key].append(task)
    candidates = []
    for key, rows in buckets.items():
        if len(rows) < MIN_PATTERN_COUNT:
            continue
        candidates.append(
            Candidate(
                task_type=key[0],
                tool_sequence=key[1],
                outcome=key[2],
                count=len(rows),
                example=rows[-1].raw,
            )
        )
    return sorted(candidates, key=lambda c: (-c.count, signature(c)))


def dedupe_and_merge(candidates: list[Candidate], store: list[dict]) -> tuple[list[dict], list[dict], list[dict], RunStats]:
    stats = RunStats(started_at="", since="", dry_run=False)
    added: list[dict] = []
    diffs: list[dict] = []
    for cand in candidates:
        sig = embed(signature(cand))
        best_i, best_sim = None, -1.0
        for i, entry in enumerate(store):
            sim = cosine(sig, entry.get("embedding", []))
            if sim > best_sim:
                best_i, best_sim = i, sim
        if best_i is not None and best_sim > MERGE_THRESHOLD:
            entry = dict(store[best_i])
            entry["hit_count"] = int(entry.get("hit_count", 0)) + 1
            entry["last_seen"] = datetime.now(timezone.utc).isoformat()
            store[best_i] = entry
            stats.merged += 1
            diffs.append({"op": "merge", "id": entry["id"], "similarity": round(best_sim, 4), "count": cand.count})
        else:
            new = {
                "id": f"k{len(store) + len(added) + 1:06d}",
                "task_type": cand.task_type,
                "tool