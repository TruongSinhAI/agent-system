```python
"""Time-series metrics store and trend report for the dashboard.

Storage
-------
One JSON object per line in ``metrics/history.jsonl`` (append-only), e.g.::

    {"date": "2024-05-01", "tasks": 42, "verified_successes": 31,
     "unverified": 11, "p50_latency_ms": 812.4, "p95_latency_ms": 2410.9,
     "kb_entries": 1204, "kb_hits": 903, "kb_hit_rate": 0.75,
     "top_retrieved_keys": ["kb:retries", "kb:timeouts"],
     "top_failure_keys": ["kb:auth", "kb:rate-limit"]}

Usage
-----
::

    python -m src.dashboard.trends --window 30d

Programmatic append::

    from src.dashboard.trends import record_day
    record_day(date="2024-05-01", tasks=42, verified_successes=31, ...)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

DEFAULT_HISTORY = os.path.join("metrics", "history.jsonl")

SPARKLINE = "▁▂▃▄▅▆▇█"

ROW_FIELDS: Sequence[str] = (
    "date",
    "tasks",
    "verified_successes",
    "unverified",
    "p50_latency_ms",
    "p95_latency_ms",
    "kb_entries",
    "kb_hits",
    "kb_hit_rate",
    "top_retrieved_keys",
    "top_failure_keys",
)

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([dwm])\s*$", re.IGNORECASE)

UNIT_DAYS = {"d": 1, "w": 7, "m": 30}


# --------------------------------------------------------------------------- #
# window handling
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> Optional[int]:
    """Return the window length in days, or ``None`` for 'all'."""
    if spec is None:
        return None
    text = str(spec).strip().lower()
    if text in {"all", "*", "every"}:
        return None
    match = _WINDOW_RE.match(text)
    if not match:
        raise ValueError(
            f"bad window {spec!r}; use e.g. 30d, 12w, 6m or 'all'"
        )
    return int(match.group(1)) * UNIT_DAYS[match.group(2)]


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #
def _coerce_row(row: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in ROW_FIELDS:
        if key in row:
            out[key] = row[key]
    if "date" in out:
        out["date"] = str(out["date"])
    for key in ("top_retrieved_keys", "top_failure_keys"):
        if key in out and out[key] is None:
            out[key] = []
    return out


def load_history(path: str = DEFAULT_HISTORY) -> List[Dict[str, Any]]:
    """Read every stored row, oldest first, skipping blank/corrupt lines."""
    rows: List[Dict[str, Any]] = []
    if not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                print(f"[trends] skipping corrupt line {lineno} in {path}",
                      file=sys.stderr)
                continue
            if isinstance(row, dict) and row.get("date"):
                rows.append(_coerce_row(row))
    rows.sort(key=lambda r: r["date"])
    return rows


def append_row(row: Dict[str, Any], path: str = DEFAULT_HISTORY) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    payload = {key: row[key] for key in ROW_FIELDS if key in row}
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=False) + "\n")


def record_day(
    date: str,
    tasks: int,
    verified_successes: int,
    unverified: int,
    p50_latency_ms: float,
    p95_latency_ms: float,
    kb_entries: int,
    kb_hits: int,
    kb_hit_rate: Optional[float] = None,
    top_retrieved_keys: Optional[Iterable[str]] = None,
    top_failure_keys: Optional[Iterable[str]] = None,
    path: str = DEFAULT_HISTORY,
) -> Dict[str, Any]:
    """Append one day's metrics row and return the row that was written."""
    if kb_hit_rate is None:
        kb_hit_rate = (kb_hits / kb_entries) if kb_entries else 0.0
    row = {
        "date": str(date),
        "tasks": int(tasks),
        "verified_successes": int(verified_successes),
        "unverified": int(unverified),
        "p50_latency_ms": float(p50_latency_ms),
        "p95_latency_ms": float(p95_latency_ms),
        "kb_entries": int(kb_entries),
        "kb_hits": int(kb_hits),
        "kb_hit_rate": round(float(kb_hit_rate), 4),
        "top_retrieved_keys": list(top_retrieved_keys or []),
        "top_failure_keys": list(top_failure_keys or []),
    }
    append_row(row, path)
    return row


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _num(row: Dict[str, Any], key: str) -> float:
    value = row.get(key)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def sparkline