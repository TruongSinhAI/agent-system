"""Dashboard widget: "Knowledge Growth" + "Automation Candidates".

Panel 1 renders a 14-day sparkline of knowledge/base.jsonl entry counts plus the
current total and the five most frequent tags.  Panel 2 clusters tasks by
normalized ``task_type`` and lists the ten busiest clusters with count, mean
latency, mean quality and a computed ``savings/day``; rows that clear both the
volume floor and the savings threshold are badged ``AUTOMATE``.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parents[3]
KNOWLEDGE_FILE = REPO_ROOT / "knowledge" / "base.jsonl"
TASKS_FILE = REPO_ROOT / "data" / "tasks.jsonl"

SPARKLINE_DAYS = 14
TOP_TAGS = 5
TOP_CLUSTERS = 10

AUTOMATE_MIN_COUNT = 20
SAVINGS_THRESHOLD = float(os.environ.get("DASHBOARD_AUTOMATE_SAVINGS", "45"))
TEMPLATED_LATENCY_ESTIMATE = float(os.environ.get("DASHBOARD_TEMPLATED_LATENCY", "12.0"))

SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"
BADGE = "AUTOMATE"

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _read_jsonl(path: Path) -> Iterable[Dict[str, Any]]:
    if not path.exists():
        return []
    records: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
    return records


def _parse_day(record: Dict[str, Any]) -> Optional[date]:
    for key in ("ts", "timestamp", "created_at", "date", "added"):
        raw = record.get(key)
        if not raw:
            continue
        if isinstance(raw, (int, float)):
            try:
                return datetime.utcfromtimestamp(raw).date()
            except (OverflowError, OSError, ValueError):
                continue
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).date()
        except ValueError:
            continue
    return None


def normalize_task_type(raw: Any) -> str:
    """Lowercase, strip punctuation/version suffixes and collapse whitespace."""
    text = str(raw or "unspecified").lower().strip()
    text = re.sub(r"\bv\d+(\.\d+)*\b", "", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split()) or "unspecified"


def sparkline(values: Sequence[int], width: int = SPARKLINE_DAYS) -> str:
    if not values:
        return "·" * width
    window = list(values)[-width:]
    window += [0] * (width - len(window))
    peak = max(window) or 1
    return "".join(SPARKLINE_RAMP[min(7, int(v / peak * 7))] for v in window)


def _fmt(value: float, digits: int = 1) -> str:
    return f"{value:,.{digits}f}"


# --------------------------------------------------------------------------- #
# Panel 1 — Knowledge Growth
# --------------------------------------------------------------------------- #


@dataclass
class KnowledgeGrowthPanel:
    total: int
    series: List[int]
    days: List[date]
    top_tags: List[Counter]

    @property
    def sparkline(self) -> str:
        return sparkline(self.series)

    def render(self) -> str:
        lines = [
            f"Knowledge Growth  {self.sparkline}",
            f"  total entries: {self.total:,}   (last {SPARKLINE_DAYS}d: {sum(self.series):,})",
            "  top tags:",
        ]
        for tag, count in self.top_tags:
            lines.append(f"    {tag:<24} {count:>6,}")
        if not self.top_tags:
            lines.append("    (no tagged entries)")
        return "\n".join(lines)


def build_knowledge_panel(path: Path = KNOWLEDGE_FILE) -> KnowledgeGrowthPanel:
    records = list(_read_jsonl(path))
    by_day: Dict[date, int] = defaultdict(int)
    tags: Counter = Counter()
    for record in records:
        day = _parse_day(record)
        if day is not None:
            by_day[day] += 1
        raw_tags = record.get("tags") or record.get("tag") or []
        if isinstance(raw_tags, str):
            raw_tags = [raw_tags]
        for tag in raw_tags:
            cleaned = str(tag).strip().lower()
            if cleaned:
                tags[cleaned] += 1

    today = date.today()
    days = [today - timedelta(days=offset) for offset in range(SPARKLINE_DAYS - 1, -1, -1)]
    series = [by_day.get(day, 0) for day in days]
    return KnowledgeGrowthPanel(
        total=len(records),
        series=series,
        days=days,
        top_tags=tags.most_common(TOP_TAGS),
    )


# --------------------------------------------------------------------------- #
# Panel 2 — Automation Candidates
# --------------------------------------------------------------------------- #


@dataclass
class Cluster:
    task_type: str
    count: int
    mean_latency: float
    mean_quality: float

    @property
    def savings_per_day(self) -> float:
        return self.count * max(0.0, self.mean_latency - TEMPLATED_LATENCY_ESTIMATE)

    @