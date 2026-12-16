"""optimizer — nightly cost/latency reduction agent (cron: 0 3 * * *).

Reads the previous day's `knowledge/base.jsonl` records, clusters tasks by
`prompt_hash` + `task_type`, and emits a ranked report of the top 10
highest-volume task patterns with their average latency, token cost and retry
rate. Any pattern with volume >= 5/day and p95 latency > 1.5x the global median
gets a candidate improvement written to `proposals/pending/` as a JSON file
holding the pattern, the measured cost and a suggested prompt or cache change.

CLI:
    optimizer list
    optimizer apply <id>
    optimizer reject <id>
    optimizer report
    proposals review            # interactive accept/reject over pending/
    proposals review --id <id>  # non-interactive accept/reject
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

ROOT = Path(os.environ.get("AGENT_ROOT", Path(__file__).resolve().parent))
KNOWLEDGE = ROOT / "knowledge" / "base.jsonl"
PROPOSALS = ROOT / "proposals" / "pending"
APPLIED = ROOT / "proposals" / "applied"
REJECTED = ROOT / "proposals" / "rejected"
CHANGELOG = ROOT / "CHANGELOG.md"

CRON = "0 3 * * *"
TOP_N = 10
MIN_VOLUME_PER_DAY = 5
P95_RATIO = 1.5
BATCH_WINDOW = 4
CACHE_TTL_S = 900
TRIM_MAX_CHARS = 400


# --------------------------------------------------------------------------- #
# knowledge records
# --------------------------------------------------------------------------- #
@dataclass
class TaskRecord:
    prompt_hash: str
    task_type: str
    ts: float
    latency_ms: float
    tokens: int
    cost_usd: float
    retries: int = 0
    prompt: str = ""
    tool_calls: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.prompt_hash}:{self.task_type}"

    @classmethod
    def from_json(cls, raw: dict) -> "TaskRecord":
        return cls(
            prompt_hash=raw.get("prompt_hash") or raw.get("prompt", "")[:12] or "unknown",
            task_type=raw.get("task_type", "unknown"),
            ts=float(raw.get("ts", time.time())),
            latency_ms=float(raw.get("latency_ms", 0.0)),
            tokens=int(raw.get("tokens", 0)),
            cost_usd=float(raw.get("cost_usd", 0.0)),
            retries=int(raw.get("retries", 0)),
            prompt=raw.get("prompt", ""),
            tool_calls=list(raw.get("tool_calls", [])),
        )


def load_records(path: Path = KNOWLEDGE) -> list[TaskRecord]:
    if not path.exists():
        return []
    out: list[TaskRecord] = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(TaskRecord.from_json(json.loads(line)))
            except json.JSONDecodeError:
                continue
    return out


def previous_day_records(records: Iterable[TaskRecord], now: float | None = None) -> list[TaskRecord]:
    """Keep only records stamped within the previous calendar day."""
    now = now if now is not None else time.time()
    today = dt.datetime.fromtimestamp(now).date()
    yesterday = today - dt.timedelta(days=1)
    out: list[TaskRecord] = []
    for r in records:
        try:
            day = dt.datetime.fromtimestamp(r.ts).date()
        except (OverflowError, OSError, ValueError):
            continue
        if day == yesterday:
            out.append(r)
    return out


def cluster_records(records: Iterable[TaskRecord]) -> dict[str, list[TaskRecord]]:
    buckets: dict[str, list[TaskRecord]] = {}
    for r in records:
        buckets.setdefault(r.key, []).append(r)
    return buckets


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return ordered[idx]


def pattern_stats(rows: list[TaskRecord], days: float = 1.0) -> dict:
    lat = [r.latency_ms for r in rows]
    return {
        "pattern": rows[0].key if rows else "unknown",
        "prompt_hash": rows[0].prompt_hash if rows else "unknown",
        "task_type": rows[0].task_type if rows else "unknown",
        "volume": len(rows),
        "volume_per_day": round(len(rows) / max(days, 1e-9), 2),
        "avg_latency_ms": round(statistics.fmean(lat), 1) if lat else 0.0,
        "p95_latency_ms": round(p95(lat), 1),
        "token_cost": sum(r.tokens for r in rows),
        "avg_token_cost": round(statistics.fmean([r.tokens for r in rows]), 1) if rows else 0.0,
        "cost_usd": round(sum(r.cost_usd for r in rows), 6),
        "retry_rate": round(sum(r.retries for r in rows) / len(rows), 3) if rows else 0.0,
        "sample_prompt": rows[0].prompt if rows else "",
        "tool_calls": sorted({t for r in rows for t in r.tool_calls}),
    }


def top_patterns(buckets: dict[str, list[TaskRecord]], n: int = TOP_N) -> list[dict]:
    stats = [pattern_stats(rows) for rows in buckets.values() if rows]
    stats.sort(key=lambda s: s["volume"], reverse=True)
    return stats[:n]


def global_median_latency(records: Iterable[TaskRecord]) -> float:
    lat = [r.latency_ms for r in records]
    return statistics.median(lat) if lat else 0.0


# --------------------------------------------------------------------------- #
# proposal generation
# --------------------------------------------------------------------------- #
def diff_prompt_trimming(stats: dict) -> tuple[str, int,