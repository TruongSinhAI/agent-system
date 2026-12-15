```python
#!/usr/bin/env python3
"""dashboard coverage -- task-type x day heatmap of log activity.

Reads JSON-lines logs, buckets records into a (task_type x day) grid over a
rolling window (30 days by default), and renders a terminal widget in which
every cell carries both the record volume and the mean `quality_score` for
that day.  A right-hand panel lists the top N `kb_gap` task types by
frequency.

`--format json` emits a stable, machine-readable payload intended for
scheduler polling (no ANSI, deterministic ordering, exit 0 on success).

Log record shape (all fields optional except `ts` and `task_type`):

    {"ts": "2024-05-02T11:04:09Z", "task_type": "kb_gap", "quality_score": 0.71,
     "gap": "kb_gap", "source": "ingest"}

`gap` may also be a boolean, or the record may carry `"event": "kb_gap"`;
any of these mark the record as a kb_gap event.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

WIDGET = "dashboard.coverage"
DEFAULT_DAYS = 30
DEFAULT_TOP = 5
KB_GAP = "kb_gap"


# --------------------------------------------------------------------------- #
# log ingestion
# --------------------------------------------------------------------------- #
def parse_ts(raw: Any) -> Optional[datetime]:
    """Parse an ISO-8601-ish timestamp into an aware UTC datetime."""
    if not isinstance(raw, str) or not raw:
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_kb_gap(rec: Dict[str, Any]) -> bool:
    gap = rec.get("gap")
    if isinstance(gap, bool):
        return gap
    if isinstance(gap, str) and gap.strip().lower() == KB_GAP:
        return True
    event = rec.get("event")
    if isinstance(event, str) and event.strip().lower() == KB_GAP:
        return True
    return False


def to_float(raw: Any) -> Optional[float]:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value == value else None  # drop NaN


def load_records(
    handle,
    start: datetime,
    end: datetime,
) -> Tuple[List[Dict[str, Any]], int]:
    """Yield in-window records; return (records, skipped_line_count)."""
    records: List[Dict[str, Any]] = []
    skipped = 0
    for lineno, line in enumerate(handle, start=1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not isinstance(rec, dict):
            skipped += 1
            continue
        ts = parse_ts(rec.get("ts") or rec.get("timestamp") or rec.get("time"))
        if ts is None:
            skipped += 1
            continue
        if ts < start or ts > end:
            continue
        task_type = rec.get("task_type") or rec.get("type") or "unknown"
        records.append(
            {
                "ts": ts,
                "day": ts.date().isoformat(),
                "task_type": str(task_type),
                "quality": to_float(rec.get("quality_score")),
                "kb_gap": is_kb_gap(rec),
                "lineno": lineno,
            }
        )
    return records, skipped


# --------------------------------------------------------------------------- #
# aggregation
# --------------------------------------------------------------------------- #
class Cell:
    __slots__ = ("volume", "score_sum", "score_n")

    def __init__(self) -> None:
        self.volume = 0
        self.score_sum = 0.0
        self.score_n = 0

    @property
    def mean(self) -> Optional[float]:
        return self.score_sum / self.score_n if self.score_n else None


def build_grid(
    records: Iterable[Dict[str, Any]],
    days: List[str],
) -> Tuple[Dict[str, Dict[str, Cell]], Dict[str, int], Dict[str, List[float]]]:
    """Return (grid[task_type][day], per-task totals, kb_gap counts per task)."""
    day_set = set(days)
    grid: Dict[str, Dict[str, Cell]] = defaultdict(dict)
    totals: Dict[str, int] = defaultdict(int)
    gap_counts: Dict[str, int] = defaultdict(int)

    for rec in records:
        day = rec["day"]
        if day not in day_set:
            continue
        task = rec["task_type"]
        cell = grid[task].get(day)
        if cell is None:
            cell = Cell()
            grid[task][day] = cell
        cell.volume += 1
        totals[task] += 1
        if rec["quality"] is not None:
            cell.score_sum += rec["quality"]
            cell.score_n += 1
        if rec["kb_gap"]:
            gap_counts[task] += 1

    return grid