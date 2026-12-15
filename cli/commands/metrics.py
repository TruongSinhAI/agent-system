"""core/metrics.py — four-dimension metrics aggregator behind `sysctl metrics`.

Reports, side by side, a 7-day and a 30-day window for:

  * success_rate   — share of tasks that finished without a terminal failure
  * p50 / p95      — task latency percentiles (ms)
  * cost_per_task  — tokens (priced) + recorded API spend, per task
  * retry_rate     — share of tasks that needed more than one attempt

History survives log rotation: every day is rolled up into
``metrics/rollups/YYYY-MM-DD.json`` and the windows are computed from those
rollups, so rotating/truncating the raw task log does not erase the series.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

# --------------------------------------------------------------------------
# paths / pricing
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent

TASK_LOG = Path(os.environ.get("SYSCTL_TASK_LOG", str(REPO_ROOT / "logs" / "tasks.jsonl")))
ROLLUP_DIR = Path(os.environ.get("SYSCTL_METRICS_DIR", str(REPO_ROOT / "metrics" / "rollups")))

ROLLUP_VERSION = 1
# USD per 1M tokens, blended in+out.
TOKEN_PRICE_PER_MTOK = float(os.environ.get("SYSCTL_TOKEN_PRICE_PER_MTOK", "3.0"))

DIMENSIONS = ("success_rate", "latency", "cost_per_task", "retry_rate")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today() -> date:
    return _now().date()


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def percentile(sorted_values: Sequence[float], pct: float) -> Optional[float]:
    """Linear-interpolation percentile over an already-sorted sequence."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * (pct / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac)


# --------------------------------------------------------------------------
# reading the task log
# --------------------------------------------------------------------------

def iter_log_entries(path: Path = TASK_LOG) -> Iterator[Dict[str, Any]]:
    """Yield decodable task-log records, skipping torn/rotated lines."""
    if not path.exists():
        return
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield record


def _normalize(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ts = _parse_ts(record.get("ts") or record.get("timestamp") or record.get("time"))
    if ts is None:
        return None
    ok = record.get("ok", record.get("success", record.get("status") == "ok"))
    attempts = record.get("attempts")
    if attempts is None:
        attempts = 2 if record.get("retried") else 1
    return {
        "ts": ts,
        "day": ts.date().isoformat(),
        "ok": bool(ok),
        "latency_ms": _as_float(record.get("latency_ms", record.get("duration_ms"))),
        "tokens_in": _as_float(record.get("tokens_in", record.get("prompt_tokens"))),
        "tokens_out": _as_float(record.get("tokens_out", record.get("completion_tokens"))),
        "api_spend_usd": _as_float(record.get("api_spend_usd", record.get("spend_usd"))),
        "attempts": max(1,