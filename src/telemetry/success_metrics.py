```python
"""Quality signal layer for telemetry.

Success/failure alone is unfalsifiable: a 100% success rate says nothing about
whether the output was good, fast, cheap, or stable. This module records a
per-task quality signal and derives the metrics needed to falsify it.

Recorded per task:
    latency_ms, retry_count, human_edits (edit distance), output_length_delta, cost_usd

Derived per task_type:
    p50 / p95 latency, mean retries, mean human-edit distance

Rollup:
    Weekly job flags any task_type whose p95 latency exceeds 2x its trailing
    30-day median p95.

Output:
    telemetry/quality.jsonl   -- append-only raw signal
    telemetry/quality_rollup.jsonl -- append-only weekly rollup verdicts
"""

from __future__ import annotations

import json
import os
import statistics
import time
from datetime import datetime, timedelta, timezone
from typing import Iterable, Iterator, Optional

QUALITY_PATH = os.environ.get("TELEMETRY_QUALITY_PATH", "telemetry/quality.jsonl")
ROLLUP_PATH = os.environ.get("TELEMETRY_ROLLUP_PATH", "telemetry/quality_rollup.jsonl")

# p95 inflation factor that trips a flag.
P95_FLAG_MULTIPLIER = 2.0
TRAILING_MEDIAN_DAYS = 30
ROLLUP_WINDOW_DAYS = 7

# task_id -> task_type. Tasks not listed fall back to the task_id prefix before
# the first "_", or "unclassified" if there is no prefix.
TASK_TYPE_REGISTRY: dict[str, str] = {}


def register_task_type(task_id: str, task_type: str) -> None:
    TASK_TYPE_REGISTRY[task_id] = task_type


def _resolve_task_type(task_id: str) -> str:
    if task_id in TASK_TYPE_REGISTRY:
        return TASK_TYPE_REGISTRY[task_id]
    prefix = task_id.split("_", 1)[0].strip()
    return prefix or "unclassified"


def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _append_jsonl(path: str, payload: dict) -> None:
    _ensure_parent(path)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True, default=str) + "\n")


def record_quality(
    task_id: str,
    latency_ms: float,
    retry_count: int,
    human_edits: int,
    output_length_delta: int,
    cost_usd: float,
    task_type: Optional[str] = None,
    recorded_at: Optional[datetime] = None,
    path: str = QUALITY_PATH,
) -> dict:
    """Append one quality signal for a completed task."""
    ts = recorded_at or datetime.now(timezone.utc)
    record = {
        "task_id": task_id,
        "task_type": task_type or _resolve_task_type(task_id),
        "latency_ms": float(latency_ms),
        "retry_count": int(retry_count),
        "human_edits": int(human_edits),
        "output_length_delta": int(output_length_delta),
        "cost_usd": float(cost_usd),
        "ts": ts.astimezone(timezone.utc).isoformat(),
    }
    _append_jsonl(path, record)
    return record


def _read_records(path: str = QUALITY_PATH) -> Iterator[dict]:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def _parse_ts(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except (ValueError, AttributeError):
        return datetime.fromtimestamp(0, timezone.utc)


def _percentile(values: list[float], pct: float) -> float:
    """Linear-interpolation percentile; returns 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] + (ordered[high] - ordered[low]) * frac)


def derived_metrics(
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    path: str = QUALITY_PATH,
) -> dict[str, dict]:
    """p50/p95 latency, mean retries, mean human-edit distance per task_type."""
    buckets: dict[str, dict[str, list[float]]] = {}
    for rec in _read_records(path):
        ts = _parse_ts(rec.get("ts", ""))
        if since and ts < since:
            continue
        if until and ts >= until:
            continue
        bucket = buckets.setdefault(
            rec.get("task_type", "unclassified"),
            {"latency": [], "retries": [], "edits": [], "delta": [], "cost": []},
        )
        bucket["latency"].append(float(rec.get("latency_ms", 0.0)))
        bucket["retries"].append(float(rec.get("retry_count", 0)))
        bucket["edits"].append(float(rec.get("human_edits", 0)))
        bucket["delta"].append(float(rec.get("output_length_delta", 0)))
        bucket["cost"].append(float(rec.get("cost_usd", 0.0)))

    out: dict[str, dict] = {}
    for task_type, b in buckets.items():
        out[task_type] = {
            "n": len(b["latency"]),
            "p50_latency_ms": round(_percentile(b["latency"], 50), 3),
            "p95_latency_ms": round(_percentile(b["latency"], 95), 3),
            "mean_retries": round(statistics.fmean(b["retries"]), 4) if b["retries"] else 0.0,
            "mean_human_edits": round(statistics.fmean