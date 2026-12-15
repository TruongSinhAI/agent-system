"""Knowledge-base bootstrap job.

Runs after every batch of 50 completed tasks, extracts
(task_signature, tool_sequence, params, duration, outcome) tuples from the task
logs, clusters them by tool-sequence hash, and writes the top-N most frequent
patterns as knowledge entries:

    {id, pattern, canonical_solution, frequency, last_seen, confidence}

Seeding replays the last 7 days of the 638 task logs into a currently-empty KB
(0 entries). Operators can preview the result before committing:

    kb seed --dry-run --limit 50
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

BATCH_SIZE = 50
SEED_WINDOW_DAYS = 7
DEFAULT_TOP_N = 50
DEFAULT_KB_PATH = Path(os.environ.get("KB_PATH", ".kb/entries.json"))
DEFAULT_LOG_DIR = Path(os.environ.get("TASK_LOG_DIR", ".tasks/logs"))
TOTAL_TASK_LOGS = 638


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class TaskTuple:
    """One extracted observation from a completed task log."""

    task_signature: str
    tool_sequence: tuple[str, ...]
    params: dict
    duration: float
    outcome: str
    seen_at: datetime

    @property
    def sequence_hash(self) -> str:
        return tool_sequence_hash(self.tool_sequence)


def tool_sequence_hash(tools: Sequence[str]) -> str:
    """Stable 16-hex-char hash of a tool sequence, used as the cluster key."""
    digest = hashlib.sha256("\x1f".join(tools).encode("utf-8")).hexdigest()
    return digest[:16]


def extract_tuples(log: dict) -> Iterator[TaskTuple]:
    """Extract (task_signature, tool_sequence, params, duration, outcome)."""
    tools = tuple(str(t) for t in log.get("tool_sequence", ()))
    if not tools:
        return
    yield TaskTuple(
        task_signature=str(log.get("task_signature", "")),
        tool_sequence=tools,
        params=dict(log.get("params", {})),
        duration=float(log.get("duration", 0.0)),
        outcome=str(log.get("outcome", "unknown")),
        seen_at=parse_timestamp(log.get("completed_at")),
    )


def parse_timestamp(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


def iter_logs(log_dir: Path, since: datetime) -> Iterator[dict]:
    """Yield task logs completed at or after `since`, oldest first."""
    for path in sorted(log_dir.glob("*.json")):
        try:
            log = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if parse_timestamp(log.get("completed_at")) >= since:
            yield log


# --------------------------------------------------------------------------- #
# Clustering
# --------------------------------------------------------------------------- #

@dataclass
class Cluster:
    sequence_hash: str
    tool_sequence: tuple[str, ...]
    signatures: list[str] = field(default_factory=list)
    params: list[dict] = field(default_factory=list)
    durations: list[float] = field(default_factory=list)
    outcomes: list[str] = field(default_factory=list)
    last_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def add(self, t: TaskTuple) -> None:
        self.signatures.append(t.task_signature)
        self.params.append(t.params)
        self.durations.append(t.duration)
        self.outcomes.append(t.outcome)
        if t.seen_at > self.last_seen:
            self.last_seen = t.seen_at

    @property
    def frequency(self) -> int:
        return len(self.outcomes)

    def canonical_solution(self) -> str:
        return " -> ".join(self.tool_sequence)

    def confidence(self) -> float:
        if not self.outcomes:
            return 0.0
        successes = sum(1 for o in self.outcomes if o == "success")
        base = successes / len(self.outcomes)
        # Reward repetition: 1 occurrence caps at 0.5, 20+ saturates near 1.0.
        repetition = min(self.frequency / 20.0, 1.0)
        return round(0.5 * base + 0.5 * repetition, 4)


def cluster(tuples: Iterable[TaskTuple]) -> dict[str, Cluster]:
    clusters: dict[str, Cluster] = {}
    for t in tuples:
        key = t.sequence_hash
        cluster = clusters.get(key)
        if cluster is None:
            cluster = Cluster(sequence_hash=key, tool_sequence=t.tool_sequence)
            clusters[key] = cluster
        cluster.add(t)
    return clusters


def top_n(clusters: dict[str, Cluster], n: int) -> list[Cluster]:
    ranked = sorted(clusters.values(), key=lambda c: (-c.frequency, c.sequence_hash))
    return ranked[:n]


# --------------------------------------------------------------------------- #
# Knowledge entries
# --------------------------------------------------------------------------- #

def to_entry(cluster: Cluster) -> dict:
    return {
        "id": f"kb-{cluster.sequence_hash}",
        "pattern": list(cluster.tool_sequence),
        "canonical_solution": cluster.canonical_solution(),
        "frequency": cluster.frequency,
        "last_seen": cluster.last_seen.isoformat(),
        "confidence": cluster.confidence(),
    }


def write_entries(path: Path, entries: Sequence[dict]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "entries": list(entries)}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)
    return len(entries)


def read_entries(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("entries", [])
    except (OSError, json.JSONDecodeError):
        return []


# --------------------------------------------------------------------------- #
# Job
# --------------------------------------------------------------------------- #

def run_batch(log_dir: Path, kb_path: Path, top_n_count: int = DEFAULT_TOP_N) -> int:
    """Post-batch hook: fold the newest 50 completed tasks into the KB."""
    tuples: list[TaskTuple] = []
    for log in list(iter_logs(log_dir, datetime.now(timezone.utc) - timedelta(days=SEED_WINDOW_DAYS)))[-BATCH_SIZE:]:
        tuples.extend(extract_tuples(log))
    entries = [to_entry(c) for c in top_n(cluster(tuples), top_n_count)]
    return write_entries(kb_path, entries)


def seed(log_dir: Path, kb_path: Path, limit: int = DEFAULT_TOP_N, dry_run: bool = False) -> dict:
    """Replay the last 7 days of task logs into the KB."""
    since = datetime.now(timezone.utc) - timedelta(days=SEED_WINDOW_DAYS)
    tuples: list[TaskTuple] = []
    logs_seen = 0
    for log in iter_logs(log_dir, since):
        logs_seen += 1
        tuples.extend(extract_tuples(log))

    existing = read_entries(kb_path)
    clusters = top_n(cluster(tuples), limit)
    entries = [to_entry(c) for c in clusters]

    if not dry_run:
        write_entries(kb_path, entries)

    return {
        "dry_run": dry_run,
        "window_days": SEED_WINDOW_DAYS,
        "logs_replayed": logs_seen,