#!/usr/bin/env python3
"""
success_trace_distiller.py

Nightly distiller over completed task records.

Pipeline
--------
1. Load completed task records (default: last 7 days of the 918 successful tasks).
2. Cluster by (task_type, tool_sequence, input_signature).
3. Keep clusters with >= 5 occurrences AND 100% success.
4. Emit candidate knowledge entries:
   {pattern, winning_prompt_template, tool_sequence, avg_latency,
    avg_tokens, confidence = occurrences / total}
5. Write candidates to knowledge/candidates.jsonl.
6. Auto-promote to knowledge/entries.jsonl only when
   confidence > 0.9 AND occurrences >= 10.

The knowledge base is currently empty (0 entries); the first run seeds it
from the trailing 7-day window.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

MIN_OCCURRENCES = 5            # cluster must appear at least this many times
REQUIRE_PERFECT_SUCCESS = True  # 100% success to be a candidate
PROMOTE_CONFIDENCE = 0.9       # strict greater-than
PROMOTE_OCCURRENCES = 10       # inclusive minimum
SEED_WINDOW_DAYS = 7
SEED_EXPECTED_TASKS = 918      # successful tasks in the trailing 7 days

KNOWLEDGE_DIR = "knowledge"
CANDIDATES_PATH = os.path.join(KNOWLEDGE_DIR, "candidates.jsonl")
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.jsonl")

SUCCESS_STATUSES = {"success", "succeeded", "ok", "completed_success"}
FAILURE_STATUSES = {"failure", "failed", "error", "timeout", "aborted", "cancelled"}


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #

@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    tool_sequence: Tuple[str, ...]
    input_signature: str
    prompt_template: str
    status: str
    latency_ms: float
    tokens: int
    completed_at: datetime
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.status.strip().lower() in SUCCESS_STATUSES

    @property
    def cluster_key(self) -> Tuple[str, Tuple[str, ...], str]:
        return (self.task_type, self.tool_sequence, self.input_signature)


@dataclass
class Cluster:
    task_type: str
    tool_sequence: Tuple[str, ...]
    input_signature: str
    tasks: List[TaskRecord] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.tasks)

    @property
    def occurrences(self) -> int:
        return sum(1 for t in self.tasks if t.succeeded)

    @property
    def success_rate(self) -> float:
        return self.occurrences / self.total if self.total else 0.0

    @property
    def avg_latency(self) -> float:
        return statistics.fmean([t.latency_ms for t in self.tasks]) if self.tasks else 0.0

    @property
    def avg_tokens(self) -> float:
        return statistics.fmean([t.tokens for t in self.tasks]) if self.tasks else 0.0


# --------------------------------------------------------------------------- #
# Ingestion
# --------------------------------------------------------------------------- #

def parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_tasks(path: str) -> List[TaskRecord]:
    records: List[TaskRecord] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"[warn] {path}:{lineno} skipped: {exc}", file=sys.stderr)
                continue
            records.append(
                TaskRecord(
                    task_id=str(obj.get("task_id", f"t{lineno}")),
                    task_type=str(obj.get("task_type", "unknown")),
                    tool_sequence=tuple(obj.get("tool_sequence", [])),
                    input_signature=str(obj.get("input_signature", "")),
                    prompt_template=str(obj.get("prompt_template", "")),
                    status=str(obj.get("status", "unknown")),
                    latency_ms=float(obj.get("latency_ms", 0.0)),
                    tokens=int(obj.get("tokens", 0)),
                    completed_at=parse_ts(obj["completed_at"]) if obj.get("completed_at")
                    else datetime.now(timezone.utc),
                    meta=obj.get("meta", {}),
                )
            )
    return records


def completed_only(tasks: Iterable[TaskRecord]) -> List[TaskRecord]:
    return [t for t in tasks if t.status.strip().lower() not in {"running", "pending", "queued"}]


def within_window(tasks: Sequence[TaskRecord], days: int, now: Optional[datetime] = None) -> List[TaskRecord]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    return [t for t in tasks if t.completed_at >= cutoff]


# --------------------------------------------------------------------------- #
# Clustering
# --------------------------------------------------------------------------- #

def cluster_tasks(tasks: Sequence[TaskRecord]) -> List[Cluster]:
    buckets: Dict[Tuple[str, Tuple[str, ...], str], Cluster] = defaultdict(
        lambda: Cluster(*[None]) if False else Cluster("", (), "")
    )
    for t in tasks:
        key = t.cluster_key
        if key not in buckets:
            buckets[key] = Cluster(key[0], key[1], key[2])
        buckets[key].tasks.append(t)
    return list(buckets.values())


def select_candidates(clusters: Sequence[Cluster]) -> List[Cluster]:
    kept = []
    for c in clusters:
        if c.total < MIN_OCCURRENCES:
            continue
        if REQUIRE_PERFECT_SUCCESS and c.success_rate < 1.0:
            continue
        kept.append(c)
    return kept


# --------------------------------------------------------------------------- #
# Candidate construction
# --------------------------------------------------------------------------- #

def winning_prompt_template(cluster: Cluster) -> str:
    """Highest-frequency prompt template among successful tasks in the cluster."""
    counts: Dict[str, int] = defaultdict(int)
    for t in cluster.tasks:
        if t.succeeded and t.prompt_template:
            counts[t.prompt_template] += 1
    if not counts:
        return ""
    best = max(counts.items(), key=lambda kv: (kv[1], len(kv[0])))
    return best[0]


def pattern_id(cluster: Cluster) -> str:
    raw = f"{cluster.task_type}|{'->'.join(cluster.tool_sequence)}|{cluster.input_signature}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def build_candidate(cluster: Cluster) -> Dict[str, Any]:
    total = cluster.total
    occurrences = cluster.occurrences
    return {
        "pattern": pattern_id(cluster),
        "task_type": cluster.task_type,
        "tool_sequence": list(cluster.tool_sequence),
        "input_signature": cluster.input_signature,
        "winning_prompt_template": winning_prompt_template(cluster),
        "avg_latency": round(cluster.avg_latency, 2),
        "avg_tokens": round(cluster.avg_tokens, 2