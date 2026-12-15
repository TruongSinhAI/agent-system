```python
"""Segmented metrics layer, `metrics` CLI, and dashboard widget emission.

The aggregate success rate is never emitted on its own: every report carries a
per-task-type breakdown so a single high-volume easy type cannot mask a
low-volume hard type sitting at 80%.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence

# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

SEGMENT_RED_FLAG_PCT = 95.0
MIN_SEGMENT_SAMPLE_COUNT = 1

# ---------------------------------------------------------------------------
# Window parsing
# ---------------------------------------------------------------------------

_WINDOW_UNITS = {
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


def parse_window(spec: str, now: Optional[datetime] = None) -> timedelta:
    """Parse `24h`, `30m`, `7d`, `2w` into a timedelta."""
    now = now or datetime.now(timezone.utc)
    text = spec.strip().lower()
    if not text or text[-1] not in _WINDOW_UNITS:
        raise ValueError(f"unparseable window: {spec!r} (expected e.g. 24h)")
    try:
        amount = int(text[:-1])
    except ValueError:
        raise ValueError(f"unparseable window: {spec!r}") from None
    if amount <= 0:
        raise ValueError(f"window must be positive: {spec!r}")
    return timedelta(0) + amount * _WINDOW_UNITS[text[-1]]


def window_start(window: timedelta, now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now - window

# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    task_type: str
    succeeded: bool
    latency_ms: float
    retries: int
    ts: datetime


# ---------------------------------------------------------------------------
# Segmentation layer
# ---------------------------------------------------------------------------


@dataclass
class Segment:
    task_type: str
    total: int = 0
    successes: int = 0
    retries: int = 0
    latencies: List[float] = field(default_factory=list)

    @property
    def success_rate_pct(self) -> float:
        if self.total == 0:
            return 0.0
        return 100.0 * self.successes / self.total

    @property
    def p50_latency_ms(self) -> float:
        return _percentile(self.latencies, 50)

    @property
    def p95_latency_ms(self) -> float:
        return _percentile(self.latencies, 95)

    @property
    def red_flag(self) -> bool:
        return self.total >= MIN_SEGMENT_SAMPLE_COUNT and self.success_rate_pct < SEGMENT_RED_FLAG_PCT


@dataclass
class SegmentedReport:
    window: str
    generated_at: datetime
    segments: Dict[str, Segment]
    total: int
    aggregate_success_rate_pct: float
    aggregate_p50_latency_ms: float
    aggregate_p95_latency_ms: float
    aggregate_retries: int

    def red_flagged(self) -> List[str]:
        return sorted(name for name, seg in self.segments.items() if seg.red_flag)

    def to_dict(self) -> dict:
        return {
            "window": self.window,
            "generated_at": self.generated_at.isoformat(),
            "aggregate": {
                "count": self.total,
                "success_rate_pct": round(self.aggregate_success_rate_pct, 1),
                "p50_latency_ms": round(self.aggregate_p50_latency_ms, 2),
                "p95_latency_ms": round(self.aggregate_p95_latency_ms, 2),
                "retries": self.aggregate_retries,
            },
            "by_task_type": {
                name: {
                    "count": seg.total,
                    "success_rate_pct": round(seg.success_rate_pct, 1),
                    "p50_latency_ms": round(seg.p50_latency_ms, 2),
                    "p95_latency_ms": round(seg.p95_latency_ms, 2),
                    "retries": seg.retries,
                    "red_flag": seg.red_flag,
                }
                for name, seg in sorted(self.segments.items())
            },
            "red_flagged_segments": self.red_flagged(),
        }


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(ordered[low])
    frac = rank - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def segment(
    records: Iterable[TaskRecord],
    window_spec: str = "24h",
    now: Optional[datetime] = None,
) -> SegmentedReport:
    """Group records by task_type and compute per-segment statistics."""
    window = parse_window(window_spec, now)
    start = window_start(window, now)

    segments: Dict[str, Segment] = defaultdict(Segment)
    all_latencies: List[float] = []
    total = 0
    successes = 0
    retries = 0

    for rec in records:
        if rec.ts < start or rec.ts > (now or datetime.now(timezone.utc)):
            continue
        seg = segments[rec.task_type]
        seg.total += 1
        seg.successes += int(rec.succeeded)
        seg.retries += max(rec.retries, 0)
        seg.latencies.append(rec.latency_ms)
        all_latencies.append(rec.latency_ms)
        total += 1
        successes += int(rec.succeeded)
        retries += max(rec.retries, 0)

    return SegmentedReport(
        window=window_spec,
        generated_at=now or datetime.now(timezone.utc),
        segments=dict(segments),
        total=total,
        aggregate_success_rate_pct=(100.0 * successes / total) if total else 0.0,
        aggregate_p50_latency_ms=_percentile(all_latencies, 50),
        aggregate_p95_latency_ms=_percentile(all_latencies, 95),
        aggregate_retries=retries,
    )


# ---------------------------------------------------------------------------
# Dashboard widget
# ---------------------------------------------------------------------------


def success_by_task_type_widget(report: SegmentedReport) -> dict:
    """Build the 'Success by Task Type' horizontal bar widget."""
    bars = [
        {
            "label": name,
            "value": round(seg.success_rate_pct, 1),
            "count": seg.total,
            "flag": "red" if seg.red_flag else None,
        }
        for name, seg in sorted(
            report.segments.items(), key=lambda kv: kv[1].success_rate_pct
        )
    ]
    return {
        "widget": "horizontal_bar",
        "title": "Success by Task Type",
        "unit": "percent",
        "max": 100.0,
        "threshold": SEGMENT_RED_FLAG_PCT,
        "bars": bars,
        "aggregate": round(report.aggregate_success_rate_pct, 1),
        "red_flag": bool(report.red_flagged()),
        "red_flagged_segments": report.red_flagged(),
    }


def render_dashboard(report: SegmentedReport) -> str:
    return json.dumps(
        {"widgets": [