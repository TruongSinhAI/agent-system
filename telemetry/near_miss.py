```python
#!/usr/bin/env python3
"""Task execution instrumentation with near-miss reporting.

Records, per task:
  * retry_count      - number of retries attempted (0 == first try succeeded)
  * fallback_used    - True when tool A failed and tool B was used instead
  * latency_ms       - wall-clock duration of the task
  * token_cost       - tokens consumed by the task

Aggregates p50 / p95 / p99 latency, then emits a daily ``near_misses`` list
covering tasks that:
  1. succeeded but took more than MAX_RETRIES retries,
  2. exceeded 2x the p95 latency, or
  3. used a fallback path.

Near misses are appended to ``telemetry/near_miss_log.jsonl`` and surfaced by
the ``--near-misses`` flag on the daily report.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

MAX_RETRIES = 2                 # > MAX_RETRIES retries == near miss
P95_MULTIPLIER = 2.0            # > p95 * 2 == near miss
NEAR_MISS_LOG = Path("telemetry/near_miss_log.jsonl")
REPORT_PATH = Path("telemetry/daily_report.json")

# Tool chain: tool A is tried first, tool B is the fallback.
TOOLS: tuple[str, str] = ("tool_a", "tool_b")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """One instrumented task execution."""

    task_id: str
    name: str
    retry_count: int = 0
    fallback_used: bool = False
    latency_ms: float = 0.0
    token_cost: int = 0
    tool: str = TOOLS[0]
    succeeded: bool = True
    started_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_json(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Latency percentiles
# ---------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = max(0, min(len(ordered) - 1, int(round(pct / 100.0 * (len(ordered) - 1)))))
    return float(ordered[rank])


def latency_stats(records: Sequence[TaskRecord]) -> dict:
    latencies = [r.latency_ms for r in records if r.latency_ms > 0]
    return {
        "count": len(latencies),
        "p50": round(percentile(latencies, 50), 3),
        "p95": round(percentile(latencies, 95), 3),
        "p99": round(percentile(latencies, 99), 3),
    }


# ---------------------------------------------------------------------------
# Near-miss detection
# ---------------------------------------------------------------------------


def near_miss_reasons(record: TaskRecord, p95: float) -> list[str]:
    """Return every near-miss reason that applies to *record*."""
    reasons: list[str] = []
    if record.succeeded and record.retry_count > MAX_RETRIES:
        reasons.append("retries_exceeded")
    if p95 > 0 and record.latency_ms > p95 * P95_MULTIPLIER:
        reasons.append("latency_over_2x_p95")
    if record.fallback_used:
        reasons.append("fallback_path")
    return reasons


def build_near_misses(records: Sequence[TaskRecord], stats: dict) -> list[dict]:
    p95 = stats["p95"]
    near_misses: list[dict] = []
    for record in records:
        reasons = near_miss_reasons(record, p95)
        if not reasons:
            continue
        entry = record.to_json()
        entry["reasons"] = reasons
        entry["p95_latency_ms"] = p95
        near_misses.append(entry)
    near_misses.sort(key=lambda e: (-len(e["reasons"]), -e["latency_ms"]))
    return near_misses


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def append_near_miss_log(near_misses: Iterable[dict], path: Path = NEAR_MISS_LOG) -> int:
    """Append near misses to the jsonl log; returns lines written."""
    if not near_misses:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with path.open("a", encoding="utf-8") as handle:
        for entry in near_misses:
            payload = dict(entry)
            payload.setdefault(
                "logged_at", datetime.now(timezone.utc).isoformat()
            )
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            written += 1
    return written


def write_daily_report(report: dict, path: Path = REPORT_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\", "utf-8")


# ---------------------------------------------------------------------------
# Instrumented execution
# ---------------------------------------------------------------------------


def run_task(
    name: str,
    fn: Callable[[], int],
    *,
    retries: int = 0,
) -> TaskRecord:
    """Execute *fn* through the tool chain, recording all metrics."""
    record = TaskRecord(task_id=uuid.uuid4().hex, name=name)
    start = time.perf_counter()
    for attempt in range(retries + 1):
        try:
            record.token_cost += fn()
            record.tool = TOOLS[0]
            record.succeeded = True
            break
        except Exception:
            record.retry_count = attempt + 1
            if attempt < retries:
                continue
            # Tool A exhausted -> fall back to tool B.
            try:
                record.token_cost += fn()
                record.tool = TOOLS[1]
                record.fallback_used = True
                record.succeeded = True
            except Exception:
                record.fallback_used = True
                record.tool = TOOLS[1]
                record.succeeded = False
    record.latency_ms = round((time.perf_counter() - start) * 1000.0, 3)
    return record


# ---------------------------------------------------------------------------
# Daily report
# ---------------------------------------------------------------------------


def build_daily_report(records: Sequence[TaskRecord], include_near_misses: bool) -> dict:
    stats = latency_stats(records)
    report = {
        "date": datetime.now(timezone.utc).date().isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tasks": len(records),
        "succeeded": sum(1 for r in records if r.succeeded),
        "failed": sum(1 for r in records if not r.succeeded),
        "retries": sum(r.retry_count for r in records),
        "fallbacks": sum(1 for r in records if r.fallback_used),
        "token_cost": sum(r.token_cost for r in records),
        "latency": stats,
    }
    near_misses = build_near_misses(records, stats)
    report["near_miss_count"] = len(near_misses)
    if include_near_misses:
        report["near_misses"] = near_misses
    return report


def format_near_misses(near_misses: Sequence[dict]) -> str:
    if not near_misses:
        return "No near misses recorded."
    lines = [f"{len(near_misses)} near miss(es):"]
    for entry in near_misses:
        lines.append(
            "  - {name} retries={retries} latency={lat}ms tokens={tok} "
            "fallback={fb} reasons={reasons}".format(
                name=entry["name"],
                retries=entry["retry_count"],
                lat=entry["latency_ms"],
                tok=entry["token_cost"],
                fb=entry["fallback_used"],
                reasons=",".join(entry["reasons"]),
            )
        )
