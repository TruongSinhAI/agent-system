```python
"""kb_health — dashboard widget for knowledge-base health.

Renders four panels:

  1. KB growth sparkline over the last 14 days, derived from the
     `ts` / `timestamp` field of every line in `data/knowledge/entries.jsonl`.
  2. Recall rate — the share of tasks whose `retrieve_top_k` call returned
     at least one match.
  3. Top 10 entries by `hit_count`, each annotated with the source task IDs
     that produced those hits.
  4. Stale entries — entries with no hit in the last 30 days, each paired
     with a `kb prune --id <id>` suggestion.

Registered in `config/dashboard.yaml`:

    widgets:
      - kb_health
"""

from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

WIDGET_ID = "kb_health"
WIDGET_TITLE = "Knowledge Base Health"

ENTRIES_PATH = os.path.join("data", "knowledge", "entries.jsonl")
TRACE_PATH = os.path.join("data", "traces", "retrieval.jsonl")

SPARKLINE_BUCKETS = 14
STALE_DAYS = 30
TOP_N = 10

_SPARK_RAMP = " .:-=+*#%@"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _parse_ts(value: Any) -> Optional[datetime]:
    """Best-effort ISO-8601 parsing; returns an aware UTC datetime or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iter_jsonl(path: str) -> Iterable[Dict[str, Any]]:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def _sparkline(counts: Sequence[int]) -> str:
    if not counts:
        return ""
    peak = max(counts) or 1
    return "".join(_SPARK_RAMP[min(len(_SPARK_RAMP) - 1, round(c / peak * (len(_SPARK_RAMP) - 1)))]
                   for c in counts)


# --------------------------------------------------------------------------- #
# panels
# --------------------------------------------------------------------------- #
@dataclass
class GrowthPanel:
    days: List[str] = field(default_factory=list)
    counts: List[int] = field(default_factory=list)

    @property
    def sparkline(self) -> str:
        return _sparkline(self.counts)

    @property
    def total(self) -> int:
        return sum(self.counts)

    def render(self) -> str:
        return (
            f"KB growth (last {SPARKLINE_BUCKETS}d)\n"
            f"{self.sparkline}\n"
            f"{self.days[0] if self.days else '-'} → "
            f"{self.days[-1] if self.days else '-'}  (+{self.total} entries)"
        )


@dataclass
class RecallPanel:
    tasks_total: int = 0
    tasks_with_match: int = 0

    @property
    def rate(self) -> float:
        return (self.tasks_with_match / self.tasks_total) if self.tasks_total else 0.0

    def render(self) -> str:
        return (
            "Recall rate\n"
            f"{self.rate:6.1%}  ({self.tasks_with_match}/{self.tasks_total} tasks "
            f"with ≥1 retrieve_top_k match)"
        )


@dataclass
class TopEntriesPanel:
    rows: List[Dict[str, Any]] = field(default_factory=list)

    def render(self) -> str:
        lines = [f"Top {TOP_N} entries by hit_count"]
        for row in self.rows:
            tasks = ", ".join(row["task_ids"]) or "—"
            lines.append(f"  {row['hit_count']:>5}  {row['id']:<24} [{tasks}]")
        return "\n".join(lines)


@dataclass
class StalePanel:
    rows: List[Dict[str, Any]] = field(default_factory=list)

    def render(self) -> str:
        if not self.rows:
            return f"Stale entries: none (no entry idle for {STALE_DAYS}d)"
        lines = [f"Stale entries (no hit in {STALE_DAYS}d)"]
        for row in self.rows:
            lines.append(
                f"  {row['id']:<24} idle {row['idle_days']:>4}d  → kb prune --id {row['id']}"
            )
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# widget
# --------------------------------------------------------------------------- #
class KbHealthWidget:
    id = WIDGET_ID
    title = WIDGET_TITLE

    def __init__(
        self,
        entries_path: str = ENTRIES_PATH,
        trace_path: str = TRACE_PATH,
        now: Optional[datetime] = None,
    ) -> None:
        self.entries_path = entries_path
        self.trace_path = trace_path
        self.now = now or datetime.now(timezone.utc)

    # -- panel 1 ---------------------------------------------------------- #
    def growth(self) -> GrowthPanel:
        start = (self.now - timedelta(days=SPARKLINE_BUCKETS - 1)).date()
        buckets: Dict[str, int] = {
            (start + timedelta(days=i)).isoformat(): 0 for i in range(SPARKLINE_BUCKETS)
        }
        for entry in _iter_jsonl(self.entries_path):
            ts = _parse_ts(entry.get("ts") or entry.get("timestamp") or entry.get("created_at"))
            if ts is None:
                continue
            key = ts.astimezone(timezone.utc).date().isoformat()
            if key in buckets:
                buckets[key] += 1
        return GrowthPanel(days=list(buckets), counts=list(buckets.values()))

    # -- panel 2 ---------------------------------------------------------- #
    def recall(self) -> RecallPanel:
        tasks: Dict[str, bool] = {}
        for rec in _iter_jsonl(self.trace_path):
            if rec.get("tool") != "retrieve_top_k":
                continue
            task_id = rec.get("task_id")
            if not task_id:
                continue
            hits = rec.get("matches") or rec.get("results") or []
            tasks[task_id] = tasks.get(task_id, False) or len(hits) > 0
       