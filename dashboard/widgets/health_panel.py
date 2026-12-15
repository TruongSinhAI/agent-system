```python
# =====================================================================
# dashboard/health_panel.py
# =====================================================================
"""HealthPanel -- operational health dashboard widget.

Renders four tiles:
  1. Task volume sparkline over the trailing 7 days.
  2. p95 latency trend versus the SLO threshold.
  3. Knowledge base growth curve with entry count and hit rate.
  4. Top-5 recurring task signatures by count.

Data sources (JSON Lines):
  data/metrics/tasks.jsonl      -- one task record per line
  data/knowledge/entries.jsonl  -- one knowledge entry per line
"""

from __future__ import annotations

import json
import os
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------- consts

SPARK_BARS = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"

#: p95 latency SLO, in milliseconds.
P95_SLO_MS = 400.0

#: Trailing window, in days, used by the volume and latency tiles.
WINDOW_DAYS = 7

#: Number of recurring signatures shown by the signature tile.
TOP_SIGNATURES = 5

DEFAULT_TASKS_PATH = os.path.join("data", "metrics", "tasks.jsonl")
DEFAULT_ENTRIES_PATH = os.path.join("data", "knowledge", "entries.jsonl")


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


def sparkline(values: Sequence[float], width: int = WINDOW_DAYS) -> str:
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
    """Arrow indicating direction across the last two non-zero points