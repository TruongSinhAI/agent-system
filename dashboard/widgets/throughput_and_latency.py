"""Dashboard widget: throughput.

Replaces the saturated success-rate panel with three signals:

1. tasks/hour sparkline over the last 24h
2. p50 / p95 / p99 task latency with a 7-day baseline overlay
3. task-mix breakdown by ``task_type`` as a stacked bar

Backed by ``src/metrics/collector.py``, which appends one JSON record per
completed task (duration + type) to ``metrics/timeseries.jsonl``.

Render with:

    dashboard --widget throughput
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

TIMESERIES_PATH = Path("metrics/timeseries.jsonl")
COLLECTOR_PATH = Path("src/metrics/collector.py")

SPARKLINE_RAMP = " .:-=+*#%@"
BASELINE_DAYS = 7
WINDOW_HOURS = 24


# --------------------------------------------------------------------------
# collector
# --------------------------------------------------------------------------
@dataclass
class TaskRecord:
    ts: float
    task_type: str
    duration_ms: float
    ok: bool = True
    worker: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "ts": self.ts,
                "task_type": self.task_type,
                "duration_ms": round(self.duration_ms, 3),
                "ok": self.ok,
                "worker": self.worker,
            },
            separators=(",", ":"),
        )


class MetricsCollector:
    """Appends per-task duration and type to ``metrics/timeseries.jsonl``."""

    def __init__(self, path: Path = TIMESERIES_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        task_type: str,
        duration_ms: float,
        *,
        ok: bool = True,
        worker: str = "",
        ts: Optional[float] = None,
    ) -> TaskRecord:
        rec = TaskRecord(
            ts=ts if ts is not None else time.time(),
            task_type=task_type,
            duration_ms=float(duration_ms),
            ok=ok,
            worker=worker,
        )
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(rec.to_json())
            fh.write("\n")
        return rec

    def read(self, since: Optional[float] = None) -> Iterator[TaskRecord]:
        if not self.path.exists():
            return iter(())
        with self.path.open("r", encoding="utf-8") as fh:
            return self._parse(fh, since)

    @staticmethod
    def _parse(fh: Iterable[str], since: Optional[float]) -> Iterator[TaskRecord]:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = float(obj.get("ts", 0.0))
            if since is not None and ts < since:
                continue
            yield TaskRecord(
                ts=ts,
                task_type=str(obj.get("task_type", "unknown")),
                duration_ms=float(obj.get("duration_ms", 0.0)),
                ok=bool(obj.get("ok", True)),
                worker=str(obj.get("worker", "")),
            )


# --------------------------------------------------------------------------
# signal computations
# --------------------------------------------------------------------------
def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * max(0.0, min(1.0, q))
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def sparkline(values: Sequence[float], width: int = 60) -> str:
    if not values:
        return ""
    buckets: List[float] = []
    step = max(1, len(values) // width)
    for i in range(0, len(values), step):
        chunk = values[i : i + step]
        buckets.append(sum(chunk) / len(chunk))
    lo, hi = min(buckets), max(buckets)
    span = hi - lo or 1.0
    return "".join(
        SPARKLINE_RAMP[min(len(SPARKLINE_RAMP) - 1, int((b - lo) / span * (len(SPARKLINE_RAMP) - 1)))]
        for b in buckets
    )


def hourly_rates(records: Sequence[TaskRecord], hours: int = WINDOW_HOURS) -> List[float]:
    now = time.time()
    start = now - hours * 3600.0
    counts = [0] * hours
    for rec in records:
        if rec.ts < start:
            continue
        idx = min(hours - 1, int((rec.ts - start) / 3600.0))
        counts[idx] += 1
    return [float(c) for c in counts]


def latency_percentiles(durations: Sequence[float]) -> Dict[str, float]:
    return {
        "p50": percentile(durations, 0.50),
        "p95": percentile(durations, 0.95),
        "p99": percentile(durations, 0.99),
    }


def baseline_percentiles(
    records: Sequence[TaskRecord], now: Optional[float] = None
) -> Dict[str, float]:
    now = now if now is not None else time.time()
    cutoff = now - BASELINE_DAYS * 86400.0
    durations = [r.duration_ms for r in records if cutoff <= r.ts < now]
    return latency_percentiles(durations)


def task_mix(records: Sequence[TaskRecord]) -> Dict[str, int]:
    return dict(Counter(r.task_type for r in records))


def stacked_bar(counts: Dict[str, int], width: int = 48) -> List[str]:
    total = sum(counts.values())
    if not total:
        return ["(no tasks)"]
    lines: List[str] = []
    for name, count in sorted(counts.items(), key=lambda kv: -kv[1]):
        share = count / total
        filled = max(1, round(share * width))
        lines.append(
            f"{name:<14} {'█' * filled}{'·' * (width - filled)} "
            f"{count:>6}  {share * 100:5.1f}%"
        )
    return lines


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def render_throughput(
    records: Sequence[TaskRecord], *, now: Optional[float] = None
) -> str:
    now = now if now is not None else time.time()
    rates = hourly_rates(records)
    current = [r.duration_ms for r in records if now - WINDOW_HOURS * 3600