```python
"""Task execution telemetry: per-task-type cost/latency tracking and perf reporting.

Wraps any task executor to record, for every invocation:

    {task_type, duration_ms, input_tokens, output_tokens, usd_cost}

into ``metrics/telemetry.jsonl`` (one JSON object per line, append-only).

A ``report perf --group-by task_type`` command then prints p50/p95/count and
daily cost per task type, raising a p95 regression alert when the current p95
exceeds the trailing 7-day baseline p95 by more than 25%.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

TELEMETRY_PATH = Path(os.environ.get("TELEMETRY_PATH", "metrics/telemetry.jsonl"))
REGRESSION_THRESHOLD = 0.25
BASELINE_DAYS = 7


# --------------------------------------------------------------------------- #
# Pricing
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class ModelPrice:
    input_per_mtok: float
    output_per_mtok: float


DEFAULT_PRICES: Mapping[str, ModelPrice] = {
    "default": ModelPrice(3.0, 15.0),
    "gpt-4o": ModelPrice(2.5, 10.0),
    "gpt-4o-mini": ModelPrice(0.15, 0.60),
    "claude-3-5-sonnet": ModelPrice(3.0, 15.0),
    "claude-3-5-haiku": ModelPrice(0.80, 4.0),
}


def usd_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    price = DEFAULT_PRICES.get(model, DEFAULT_PRICES["default"])
    return round(
        input_tokens / 1_000_000 * price.input_per_mtok
        + output_tokens / 1_000_000 * price.output_per_mtok,
        6,
    )


# --------------------------------------------------------------------------- #
# Recording
# --------------------------------------------------------------------------- #

class TelemetryWriter:
    """Append-only JSONL writer for task telemetry records."""

    def __init__(self, path: Path = TELEMETRY_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, record: Mapping[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")


def _extract_usage(result: Any) -> tuple[int, int]:
    """Pull token counts out of an executor result, best-effort."""
    if isinstance(result, Mapping):
        usage = result.get("usage") or result
        return int(usage.get("input_tokens", 0) or 0), int(usage.get("output_tokens", 0) or 0)
    usage = getattr(result, "usage", None)
    if usage is not None:
        return int(getattr(usage, "input_tokens", 0) or 0), int(getattr(usage, "output_tokens", 0) or 0)
    return 0, 0


class TrackedExecutor:
    """Wraps ``executor(task_type, payload) -> result`` and records telemetry."""

    def __init__(
        self,
        executor: Callable[..., Any],
        writer: Optional[TelemetryWriter] = None,
        model: str = "default",
    ) -> None:
        self.executor = executor
        self.writer = writer or TelemetryWriter()
        self.model = model

    def __call__(self, task_type: str, payload: Any = None, **kwargs: Any) -> Any:
        started = time.perf_counter()
        error: Optional[str] = None
        result: Any = None
        try:
            result = self.executor(task_type, payload, **kwargs)
            return result
        except Exception as exc:  # record failures too, then re-raise
            error = type(exc).__name__
            raise
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 3)
            in_tok, out_tok = _extract_usage(result)
            self.writer.write(
                {
                    "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "task_type": task_type,
                    "duration_ms": duration_ms,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "usd_cost": usd_cost(self.model, in_tok, out_tok),
                    "error": error,
                }
            )


# --------------------------------------------------------------------------- #
# Querying / aggregation
# --------------------------------------------------------------------------- #

def read_records(path: Path = TELEMETRY_PATH) -> List[Dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    records: List[Dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return float(ordered[int(pos)])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


@dataclass
class GroupStats:
    task_type: str
    count: int = 0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    usd_cost: float = 0.0
    daily_cost: float = 0.0
    baseline_p95_ms: float = 0.0
    regression: bool = False
    deltas: List[str] = field(default_factory=list)

    def as_row(self) -> Dict[str, Any]:
        return {
            "task_type": self.task_type,
            "count": self.count,
            "p50_ms": round(self.p50_ms, 2),
            "p95_ms": round(self.p95_ms, 2),
            "usd_cost": round(self.usd_cost, 4),
            "daily_cost": round(self.daily_cost, 4),
            "baseline_p95_ms": round(self.baseline_p95_ms, 2),
            "regression": self.regression,
        }


def _day(ts: str) -> str:
    return ts[:10]


def build_stats(
    records: Iterable[Mapping[str, Any]],
    group_by: str = "task_type",
    now: Optional[datetime] = None,
    baseline_days: int = BASELINE_DAYS,
    threshold: float = REGRESSION_THRESHOLD,
) -> List[GroupStats]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=baseline_days)

    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rec in records:
        key = str(rec.get(group_by, "unknown"))
        buckets[key].append(rec)

    stats: List[GroupStats] = []
    for key, recs in sorted(buckets.items()):
        durations = [float(r.get("duration_ms", 0.0)) for r in recs]
        cost = sum(float(r.get("usd_cost", 0.0)) for r in recs)

        by_day: Dict[str, float] = defaultdict(float)
        for r in recs:
            by_day[_day(str(r.get("ts", "")))] += float(r.get("usd_cost", 0.0))
        days = max(len(by_day), 1)

        baseline_recs = [
            r for r in recs
            if str(r.get("ts", "")) < cutoff.isoformat(timespec="seconds")
        ]
        baseline_p95 = _percentile(
            [float(r.get("duration