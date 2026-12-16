"""TelemetryBreakdown — dashboard widget rendering four panels from the run log.

Panels
------
1. ``volume_panel``      task volume + success rate, split by ``task_type``
2. ``latency_panel``     p50 / p95 / p99 latency per ``task_type`` as sparklines
3. ``cost_panel``        token + cost per ``task_type`` with a 7-day trend
4. ``coverage_gauge``    fraction of today's tasks that matched an existing KB
                         entry via ``store.query``

CLI
---
    python telemetry_breakdown.py --run-log runs.jsonl
    python telemetry_breakdown.py --run-log runs.jsonl --export json

``--export json`` appends one compact snapshot record per invocation to
``metrics/history.jsonl`` so cron can accumulate history without a database.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

HISTORY_PATH = Path("metrics") / "history.jsonl"
SPARK_RAMP = " .:-=+*#%@"
TREND_BUCKETS = 7


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _parse_ts(value: Any) -> datetime:
    """Best-effort ISO-8601 parse; falls back to epoch so rows are never dropped."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty slice."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil(pct / 100.0 * len(ordered)) - 1))
    return float(ordered[rank])


def sparkline(values: Sequence[float], width: int = 24) -> str:
    """Render a value series as a fixed-width Unicode sparkline."""
    if not values:
        return ""
    if len(values) > width:
        step = len(values) / width
        values = [values[int(i * step)] for i in range(width)]
    lo, hi = min(values), max(values)
    span = hi - lo
    out = []
    for v in values:
        idx = 0 if span == 0 else int((v - lo) / span * (len(SPARK_RAMP) - 1))
        out.append(SPARK_RAMP[idx])
    return "".join(out)


def pct(numerator: float, denominator: float) -> float:
    return 0.0 if not denominator else round(100.0 * numerator / denominator, 1)


def fmt_money(amount: float) -> str:
    return f"${amount:,.4f}" if amount < 1 else f"${amount:,.2f}"


def fmt_tokens(count: float) -> str:
    for unit, div in (("k", 1_000), ("M", 1_000_000), ("B", 1_000_000_000)):
        if abs(count) >= div:
            return f"{count / div:,.1f}{unit}"
    return f"{count:,.0f}"


# --------------------------------------------------------------------------- #
# run log
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RunRecord:
    task_id: str
    task_type: str
    ts: datetime
    latency_ms: float
    tokens_in: int
    tokens_out: int
    cost: float
    success: bool
    kb_matched: bool
    kb_query: str = ""

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "RunRecord":
        task_type = str(raw.get("task_type") or "unknown")
        return cls(
            task_id=str(raw.get("task_id") or raw.get("id") or ""),
            task_type=task_type,
            ts=_parse_ts(raw.get("ts") or raw.get("timestamp")),
            latency_ms=float(raw.get("latency_ms") or 0.0),
            tokens_in=int(raw.get("tokens_in") or 0),
            tokens_out=int(raw.get("tokens_out") or 0),
            cost=float(raw.get("cost") or 0.0),
            success=bool(raw.get("success", raw.get("ok", False))),
            kb_matched=bool(raw.get("kb_matched", raw.get("kb_hit", False))),
            kb_query=str(raw.get("kb_query") or ""),
        )


def load_run_log(path: Path) -> list[RunRecord]:
    if not path.exists():
        return []
    records: list[RunRecord] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"warn: {path}:{lineno} unparsable ({exc})", file=sys.stderr)
                continue
            if isinstance(raw, dict):
                records.append(RunRecord.parse(raw))
    return records


# --------------------------------------------------------------------------- #
# aggregation
# --------------------------------------------------------------------------- #
@dataclass
class TypeBucket:
    task_type: str
    total: int = 0
    succeeded: int = 0
    latencies: list[float] = field(default_factory=list)
    tokens: int = 0
    cost: float = 0.0
    kb_matched: int = 0

    @property
    def success_rate(self) -> float:
        return pct(self.succeeded, self.total)

    @property
    def p50(self) -> float:
        return percentile(self.latencies, 50)

    @property
    def p95(self) -> float:
        return percentile(self.latencies, 95)

    @property
    def p99(self) -> float:
        return percentile(self.latencies, 99)


def bucket_by_type(records: Iterable[RunRecord]) -> dict[str, TypeBucket]:
    buckets: dict[str, TypeBucket] = {}
    for rec in records:
        b = buckets.setdefault(rec.task_type, TypeBucket(rec.task_type))
        b.total += 1
        b.succeeded += int(rec.success)
        b.latencies.append(rec.latency_ms)
        b.tokens += rec.tokens
        b.cost += rec.cost
        b.kb_matched += int(rec.kb_matched)
    return dict(sorted(buckets.items(), key=lambda kv: -kv[1].total))


def daily_series(
    records: Iterable[RunRecord], days: int = TREND_BUCKETS
) -> dict[str, list[float]]:
    """Per-day token and cost totals for the trailing ``days`` window."""
    today = max((r.ts for r in records), default=datetime.now(timezone.utc))
    today = today.astimezone(timezone.utc).date()
    window = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    tokens = dict.fromkeys(window, 0.0)
    cost = dict.fromkeys(window, 0.0)
    for