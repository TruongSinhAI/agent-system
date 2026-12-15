```python
"""throughput_trend — dashboard widget + backing metrics endpoint.

Panels
------
1. `volume_sparkline`  — 30-day daily task volume sparkline, 7-day moving
                         average overlay, projected capacity line.
2. `latency_histogram` — p50 / p95 / p99 latency distribution histogram,
                         bucketed per task type.
3. `kb_coverage_gauge` — "knowledge coverage": % of today's tasks matched to
                         an existing KB playbook.

Backing API
-----------
GET /api/metrics/trend?window=30d
    -> [{date, count, p50, p95, p99, kb_hit_rate}, ...]
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from html import escape
from typing import Dict, Iterable, List, Optional, Sequence

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(prefix="/api/metrics", tags=["metrics"])

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 90
MOVING_AVG_WINDOW = 7
LATENCY_BUCKETS_MS = (0, 25, 50, 100, 200, 400, 800, 1600, 3200, 6400)
PERCENTILES = (50, 95, 99)

# Projected capacity: steady-state tasks/day the team can absorb, plus a
# weekly ramp (fractional growth applied per 7 days) used to draw the
# forward-projected capacity line on the sparkline.
PROJECTED_CAPACITY_PER_DAY = 420
CAPACITY_WEEKLY_RAMP = 0.03


@dataclass(frozen=True)
class DayMetric:
    date: date
    count: int
    p50: float
    p95: float
    p99: float
    kb_hit_rate: float  # 0.0 .. 1.0


@dataclass
class TrendPayload:
    window_days: int
    days: List[DayMetric]
    moving_average: List[Optional[float]]
    projected_capacity: List[float]
    latency_histogram: Dict[str, List[Dict[str, object]]]
    kb_coverage: Dict[str, object]

    def as_json(self) -> List[Dict[str, object]]:
        """Shape returned by GET /api/metrics/trend."""
        return [
            {
                "date": d.date.isoformat(),
                "count": d.count,
                "p50": round(d.p50, 2),
                "p95": round(d.p95, 2),
                "p99": round(d.p99, 2),
                "kb_hit_rate": round(d.kb_hit_rate, 4),
            }
            for d in self.days
        ]


# --------------------------------------------------------------------------
# pure helpers
# --------------------------------------------------------------------------


def parse_window(window: str) -> int:
    """`30d` -> 30. Rejects anything outside 1..MAX_WINDOW_DAYS."""
    token = (window or "").strip().lower()
    if not token.endswith("d"):
        raise HTTPException(status_code=422, detail="window must look like '30d'")
    raw = token[:-1]
    if not raw.isdigit():
        raise HTTPException(status_code=422, detail="window must be <n>d")
    days = int(raw)
    if days < 1 or days > MAX_WINDOW_DAYS:
        raise HTTPException(
            status_code=422,
            detail=f"window must be between 1d and {MAX_WINDOW_DAYS}d",
        )
    return days


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile on a pre-sorted sequence."""
    if not values:
        return 0.0
    if pct <= 0:
        return float(values[0])
    if pct >= 100:
        return float(values[-1])
    rank = max(0, min(len(values) - 1, math.ceil(pct / 100.0 * len(values)) - 1))
    return float(values[rank])


def moving_average(values: Sequence[float], window: int = MOVING_AVG_WINDOW) -> List[Optional[float]]:
    """Trailing mean; leading entries are None until the window fills."""
    out: List[Optional[float]] = []
    running = 0.0
    for i, v in enumerate(values):
        running += v
        if i >= window:
            running -= values[i - window]
        out.append(running / (i + 1) if i >= window - 1 else None)
    return out


def projected_capacity(today: date, days: int) -> List[float]:
    """Capacity line: base rate compounded weekly from `today` forward."""
    out: List[float] = []
    for i in range(days):
        weeks = i / 7.0
        out.append(PROJECTED_CAPACITY_PER_DAY * ((1 + CAPACITY_WEEKLY_RAMP) ** weeks))
    return out


def histogram_from_latencies(latencies_ms: Sequence[float]) -> Dict[str, object]:
    """Bucket latencies into LATENCY_BUCKETS_MS and attach percentile markers."""
    counts = [0] * (len(LATENCY_BUCKETS_MS) - 1)
    for ms in latencies_ms:
        for i in range(len(counts) - 1):
            if ms < LATENCY_BUCKETS_MS[i + 1]:
                counts[i] += 1
                break
        else:
            counts[-1] += 1
    buckets = [
        {"from_ms": LATENCY_BUCKETS_MS[i], "to_ms": LATENCY_BUCKETS_MS[i + 1], "count": counts[i]}
        for i in range(len(counts))
    ]
    ordered = sorted(latencies_ms)
    return {
        "buckets": buckets,
        "total": len(latencies_ms),
        "p50": round(percentile(ordered, 50), 2),
        "p95": round(percentile(ordered, 95), 2),
        "p99": round(percentile(ordered, 99), 2),
    }


def kb_coverage(today_metrics: Optional[DayMetric], today_total: int) -> Dict[str, object]:
    """Knowledge coverage gauge: matched tasks / total tasks, today only."""
    if today_total <= 0:
        return {"date": None, "matched": 0, "total": 0, "coverage": 0.0}
    matched = 0
    if today_metrics is not None:
        matched = int(round(today_metrics.kb