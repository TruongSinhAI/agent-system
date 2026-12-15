```python
#!/usr/bin/env python3
"""Run ledger: append-only JSONL telemetry for agent tasks, plus reporting CLI.

Storage
-------
All runs are appended to `.ledger/runs.jsonl` (one JSON object per line).
Each record has the shape:

    {
      "id": "<uuid4 hex>",
      "ts": "2024-05-01T12:00:00.000000+00:00",
      "task_type": "code_review",
      "status": "ok",
      "duration_ms": 1834,
      "tokens_in": 4210,
      "tokens_out": 612,
      "cost_usd": 0.0134,
      "retry_count": 0,
      "model": "gpt-4o",
      "cache_hit": false
    }

Usage
-----
    ledger record --task-type code_review --status ok --duration-ms 1834 ...
    ledger report [--window 7d] [--group-by task_type]
    ledger top --by cost|duration [--window 7d] [--limit 10]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

LEDGER_DIR = Path(os.environ.get("LEDGER_DIR", ".ledger"))
LEDGER_PATH = LEDGER_DIR / "runs.jsonl"

FIELDS = (
    "id",
    "ts",
    "task_type",
    "status",
    "duration_ms",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "retry_count",
    "model",
    "cache_hit",
)

TOP_LIMIT = 10


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def append_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Append one normalized record to the ledger and return it."""
    normalized = {
        "id": record.get("id") or uuid.uuid4().hex,
        "ts": record.get("ts") or _now_iso(),
        "task_type": record.get("task_type") or "unknown",
        "status": record.get("status") or "ok",
        "duration_ms": int(record.get("duration_ms") or 0),
        "tokens_in": int(record.get("tokens_in") or 0),
        "tokens_out": int(record.get("tokens_out") or 0),
        "cost_usd": float(record.get("cost_usd") or 0.0),
        "retry_count": int(record.get("retry_count") or 0),
        "model": record.get("model") or "unknown",
        "cache_hit": bool(record.get("cache_hit", False)),
    }
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    with LEDGER_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(normalized, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return normalized


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def iter_records(path: Path = LEDGER_PATH) -> Iterator[Dict[str, Any]]:
    """Yield records, skipping blank and malformed lines."""
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj


def parse_window(spec: Optional[str]) -> Optional[datetime]:
    """Convert '7d', '36h', '30m', '90s' into an inclusive lower-bound datetime."""
    if not spec:
        return None
    spec = spec.strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    if spec[-1] in units:
        try:
            seconds = float(spec[:-1]) * units[spec[-1]]
        except ValueError:
            raise SystemExit(f"invalid window: {spec!r}")
    else:
        try:
            seconds = float(spec)
        except ValueError:
            raise SystemExit(f"invalid window: {spec!r}")
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def _parse_ts(ts: Any) -> Optional[datetime]:
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def filter_window(
    records: Iterable[Dict[str, Any]], since: Optional[datetime]
) -> List[Dict[str, Any]]:
    if since is None:
        return list(records)
    out = []
    for rec in records:
        dt = _parse_ts(rec.get("ts"))
        if dt is None or dt >= since:
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile on a sorted copy of `values`."""
    if not values:
        return 0.0
    data = sorted(values)
    if len(data) == 1:
        return float(data[0])
    pos = (len(data) - 1) * (pct / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(data) - 1)
    frac = pos - lo
    return float(data[lo] + (data[hi] - data[lo]) * frac)


def latency_stats(records: Sequence[Dict[str, Any]]) -> Dict[str, float]:
    durations = [float(r.get("duration_ms") or 0) for r in records]
    return {
        "n": len(durations),
        "p50": percentile(durations, 50),
        "p95": percentile(durations, 95),
        "p99": percentile(durations, 99),
    }


def group_records(
    records: Sequence[Dict[str, Any]], group_by: str
) -> Dict[str, List[Dict[str, Any]]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rec in records:
        key = str(rec.get(group_by) or "unknown") if group_by else "all"
        buckets[key].append(rec)
    return buckets


def summarize_group(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(records)
    lat = latency_stats(records)
    cost = sum(float(r.get("cost_usd") or 0.0) for r in records)
    retries = sum(1 for r in records if int(r.get("retry_count") or 0) > 0)
    cache_hits = sum(1 for r in records if bool(r.get("cache_hit")))
    return {
        "n": n,
        "p50": lat["p50"],
        "p95": lat["p95"],
        "p99": lat["p99"],
        "cost_total": cost,
        "cost_per_task": cost / n if n else 0.0,
        "retry_rate": retries / n if n else 0.0,
        "cache_hit_rate": cache_hits / n if n else 0.0,
    }


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _ms(value: float) -> str:
    if