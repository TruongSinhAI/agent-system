```python
# =====================================================================
# dashboard/health_panel.py
# =====================================================================
"""HealthPanel -- operational health dashboard widget.

Renders four tiles:
  1. Tasks/day sparkline over the trailing 14 days.
  2. Success-rate trend (per-day success ratio, not a single binary rate).
  3. p50 / p95 latency versus the SLO threshold.
  4. Knowledge base entry growth curve with cumulative entry count.

The previously surfaced metric was a single binary success rate that
always read 100.0%; it is replaced by the per-day trend above.

Data sources (JSON Lines):
  data/metrics/tasks.jsonl      -- one task record per line
  data/knowledge/entries.jsonl  -- one knowledge entry per line

Usage:
  from dashboard.health_panel import HealthPanel, mount

  mount(app)                      # prepends the panel to the dashboard route
  html = HealthPanel().render()   # HTML fragment
  $ python -m dashboard.health_panel --json
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------- consts

SPARK_BARS = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
BLOCK = len(SPARK_BARS)

#: p95 latency SLO, in milliseconds.
P95_SLO_MS = 400.0

#: p50 latency target, in milliseconds.
P50_TARGET_MS = 120.0

#: Trailing window, in days, used by the latency and success-rate tiles.
WINDOW_DAYS = 7

#: Trailing window, in days, used by the volume sparkline tile.
VOLUME_WINDOW_DAYS = 14

#: Number of recurring signatures shown by the signature tile.
TOP_SIGNATURES = 5

DEFAULT_TASKS_PATH = os.path.join("data", "metrics", "tasks.jsonl")
DEFAULT_ENTRIES_PATH = os.path.join("data", "knowledge", "entries.jsonl")

#: Route the panel is mounted onto, and its position within that route.
DASHBOARD_ROUTE = "/"
MOUNT_POSITION = "top"


# ------------------------------------------------------------ utilities

def _parse_ts(value: Any) -> Optional[datetime]:
    """Best-effort ISO-8601 / epoch parse; returns an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _day_key(dt: datetime) -> str:
    return dt.date().isoformat()


def _read_jsonl(path: str) -> List[Dict[str, Any]]:
    """Read a JSON Lines file, skipping blank and malformed lines."""
    rows: List[Dict[str, Any]] = []
    if not path or not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def _p95(values: Sequence[float]) -> float:
    """Nearest-rank 95th percentile; 0.0 for an empty sequence."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(round(0.95 * len(ordered))) - 1))
    return float(ordered[idx])


def _p50(values: Sequence[float]) -> float:
    """Nearest-rank 50th percentile; 0.0 for an empty sequence."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(round(0.50 * len(ordered))) - 1))
    return float(ordered[idx])


def sparkline(values: Sequence[float], width: int = VOLUME_WINDOW_DAYS) -> str:
    """Render a unicode block sparkline, right-aligned to `width`."""
    series = list(values)[-width:]
    if not series:
        return ""
    lo, hi = min(series), max(series)
    span = hi - lo
    if span <= 0:
        return SPARK_BARS[BLOCK // 2] * len(series)
    out = []
    for v in series:
        step = int(round((v - lo) / span * (BLOCK - 1)))
        out.append(SPARK_BARS[max(0, min(BLOCK - 1, step))])
    return "".join(out)


def _trend(series: Sequence[float]) -> str:
    """Arrow indicating direction across the last two non-zero points."""
    pts = [v for v in series if v]
    if len(pts) < 2:
        return "\u2192"
    delta = pts[-1] - pts[-2]
    if delta > 0:
        return "\u2197"
    if delta < 0:
        return "\u2198"
    return "\u2192"


def _recent_days(end: Optional[datetime], days: int) -> List[str]:
    anchor = end or datetime.now(tz=timezone.utc)
    return [(anchor - timedelta(days=offset)).date().isoformat()
            for offset in range(days - 1, -1, -1)]


def _is_success(row: Dict[str, Any]) -> bool:
    for key in ("ok", "success", "succeeded"):
        if key in row:
            return bool(row[key])
    status = str(row.get("status", "")).strip().lower()
    if status:
        return status in {"ok", "success", "succeeded", "done", "complete"}
    return True


def _latency_ms(row: Dict[str, Any]) -> Optional[float]:
   