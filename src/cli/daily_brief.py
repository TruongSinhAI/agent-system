"""Daily digest CLI command: `brief --date today`.

Produces a markdown + JSON digest at ``reports/brief_YYYY-MM-DD.md`` covering:

* task volume for the day
* tier breakdown (sourced from ``success_criteria.yaml``)
* top 5 slowest task types
* top 5 highest-cost task types
* near-miss outliers
* knowledge-base growth (entries added / hits / misses)
* knowledge gaps (task types with zero matching KB entries)

Registered in ``src/cli/registry.py`` and scheduled via cron at 23:55.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import yaml

TOP_N = 5
NEAR_MISS_THRESHOLD = 0.90  # score >= 90% of a passing threshold counts as a near miss

REPORTS_DIR = Path("reports")
SUCCESS_CRITERIA_PATH = Path("config/success_criteria.yaml")
KB_INDEX_PATH = Path("kb/index.jsonl")


# --------------------------------------------------------------------------
# Data containers
# --------------------------------------------------------------------------
@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    tier: str
    started_at: datetime
    duration_s: float
    cost_usd: float
    score: float
    passed: bool
    kb_entry_ids: Sequence[str] = ()


@dataclass
class Digest:
    day: date
    volume: int
    tier_breakdown: Dict[str, int] = field(default_factory=dict)
    slowest_task_types: List[Dict[str, Any]] = field(default_factory=list)
    costliest_task_types: List[Dict[str, Any]] = field(default_factory=list)
    near_misses: List[Dict[str, Any]] = field(default_factory=list)
    kb_growth: Dict[str, int] = field(default_factory=dict)
    knowledge_gaps: List[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(
            {
                "date": self.day.isoformat(),
                "volume": self.volume,
                "tier_breakdown": self.tier_breakdown,
                "top_slowest_task_types": self.slowest_task_types,
                "top_highest_cost_task_types": self.costliest_task_types,
                "near_miss_outliers": self.near_misses,
                "kb_growth": self.kb_growth,
                "knowledge_gaps": self.knowledge_gaps,
            },
            indent=2,
            sort_keys=True,
        )

    def to_markdown(self) -> str:
        lines = [f"# Daily Brief — {self.day.isoformat()}", ""]
        lines += ["## Volume", "", f"- Tasks: **{self.volume}**", ""]

        lines += ["## Tier breakdown", "", "| Tier | Tasks |", "| --- | --- |"]
        lines += [f"| {tier} | {count} |" for tier, count in sorted(self.tier_breakdown.items())]
        lines.append("")

        lines += [
            "## Top 5 slowest task types",
            "",
            "| Task type | Avg duration (s) | Count |",
            "| --- | --- | --- |",
        ]
        lines += [
            f"| {row['task_type']} | {row['avg_duration_s']} | {row['count']} |"
            for row in self.slowest_task_types
        ]
        lines.append("")

        lines += [
            "## Top 5 highest-cost task types",
            "",
            "| Task type | Total cost (USD) | Count |",
            "| --- | --- | --- |",
        ]
        lines += [
            f"| {row['task_type']} | {row['total_cost_usd']} | {row['count']} |"
            for row in self.costliest_task_types
        ]
        lines.append("")

        lines += [
            "## Near-miss outliers",
            "",
            "| Task | Type | Score | Threshold |",
            "| --- | --- | --- | --- |",
        ]
        lines += [
            f"| {row['task_id']} | {row['task_type']} | {row['score']} | {row['threshold']} |"
            for row in self.near_misses
        ]
        lines.append("")

        lines += [
            "## Knowledge-base growth",
            "",
            f"- Entries added: **{self.kb_growth.get('entries_added', 0)}**",
            f"- Hits: **{self.kb_growth.get('hits', 0)}**",
            f"- Misses: **{self.kb_growth.get('misses', 0)}**",
            "",
        ]

        lines += ["## Knowledge gaps", ""]
        if self.knowledge_gaps:
            lines += [f"- {task_type}" for task_type in self.knowledge_gaps]
        else:
            lines.append("- None")
        lines.append("")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def resolve_day(value: str) -> date:
    if value in ("today", "now"):
        return date.today()
    return datetime.strptime(value, "%Y-%m-%d").date()


def load_tier_thresholds(path: Path = SUCCESS_CRITERIA_PATH) -> Dict[str, float]:
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text()) or {}
    tiers = raw.get("tiers", raw)
    return {
        str(name): float(spec.get("score_threshold", 0.0))
        for name, spec in tiers.items()
        if isinstance(spec, Mapping)
    }


def load_tasks(day: date) -> List[TaskRecord]:
    from src.storage.tasks import iter_tasks_for_day  # local import avoids cycle

    return list(iter_tasks_for_day(day))


def load_kb_events(day: date) -> Dict[str, int]:
    from src.kb.store import kb_growth_for_day  # local import avoids cycle

    return kb_growth_for_day(day)


# --------------------------------------------------------------------------
# Digest construction
# --------------------------------------------------------------------------
def build_digest(day: date) -> Digest:
    tasks = load_tasks(day)
    thresholds = load_tier_thresholds()

    tier_breakdown: Dict[str, int] = {}
    durations: Dict[str, List[float]] = {}
    costs: Dict[str, float] = {}
    counts: Dict[str, int] = {}
    near_misses: List[Dict[str, Any]] = []
    matched_types = set()

    for task in tasks:
        tier_breakdown[task.tier] = tier_breakdown.get(task.tier, 0) + 1
        durations.setdefault(task.task_type, []).append(task.duration_s)
        costs[task.task_type] = costs.get(task.task_type, 0.0) + task.cost_usd
        counts[task.task_type] = counts.get(task.task_type, 0) + 1
        if task.kb_entry_ids:
            matched_types.add(task.task_type)
        threshold = thresholds.get(task.tier, 0.0)
        if not task.passed and threshold and task.score >= threshold * NEAR_MISS_THRESHOLD:
            near_misses.append(