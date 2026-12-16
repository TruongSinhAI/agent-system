"""Efficiency tracking for agent tasks.

Records per-task latency (p50/p95), token/credit spend, tool-call count and
retry count for every completed task, grouped by task type. Exposed via:

    agent metrics efficiency --by task_type --sort tokens

`--budget` flags task types whose p95 latency exceeds the configured ceiling.
The top-3 most expensive task types are wired into the daily summary output.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence

BUDGET_CEILING_MS_ENV = "AGENT_EFFICIENCY_P95_BUDGET_MS"
DEFAULT_BUDGET_CEILING_MS = 45_000.0
TOP_N_SUMMARY = 3


@dataclass
class TaskRecord:
    task_type: str
    task_id: str
    latency_ms: float
    tokens_in: int
    tokens_out: int
    credits: float
    tool_calls: int
    retries: int
    completed_at: float = field(default_factory=time.time)

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass
class TaskTypeStats:
    task_type: str
    count: int = 0
    latencies: List[float] = field(default_factory=list)
    tokens: int = 0
    credits: float = 0.0
    tool_calls: int = 0
    retries: int = 0

    def add(self, rec: TaskRecord) -> None:
        self.count += 1
        self.latencies.append(rec.latency_ms)
        self.tokens += rec.tokens
        self.credits += rec.credits
        self.tool_calls += rec.tool_calls
        self.retries += rec.retries

    def p50_ms(self) -> float:
        return _percentile(self.latencies, 0.50)

    def p95_ms(self) -> float:
        return _percentile(self.latencies, 0.95)

    def as_row(self, budget_ceiling_ms: Optional[float] = None) -> Dict[str, object]:
        row: Dict[str, object] = {
            "task_type": self.task_type,
            "count": self.count,
            "latency_p50_ms": round(self.p50_ms(), 2),
            "latency_p95_ms": round(self.p95_ms(), 2),
            "tokens": self.tokens,
            "credits": round(self.credits, 4),
            "tool_calls": self.tool_calls,
            "retries": self.retries,
        }
        if budget_ceiling_ms is not None:
            row["over_budget"] = self.p95_ms() > budget_ceiling_ms
        return row


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


class EfficiencyTracker:
    """Accumulates per-task-type efficiency metrics for completed tasks."""

    def __init__(
        self,
        budget_ceiling_ms: Optional[float] = None,
        records: Iterable[TaskRecord] = (),
    ) -> None:
        self.budget_ceiling_ms = (
            budget_ceiling_ms
            if budget_ceiling_ms is not None
            else float(os.environ.get(BUDGET_CEILING_MS_ENV, DEFAULT_BUDGET_CEILING_MS))
        )
        self._by_type: Dict[str, TaskTypeStats] = defaultdict(
            lambda: TaskTypeStats(task_type="")
        )
        for rec in records:
            self.record(rec)

    def record(self, rec: TaskRecord) -> TaskTypeStats:
        stats = self._by_type[rec.task_type]
        if not stats.task_type:
            stats.task_type = rec.task_type
        stats.add(rec)
        return stats

    def stats(self) -> Dict[str, TaskTypeStats]:
        return dict(self._by_type)

    def rows(self, sort: str = "tokens") -> List[Dict[str, object]]:
        return sorted(
            (s.as_row(self.budget_ceiling_ms) for s in self._by_type.values()),
            key=lambda r: r.get(sort, 0) or 0,
            reverse=True,
        )

    def over_budget(self) -> List[Dict[str, object]]:
        return [r for r in self.rows() if r.get("over_budget")]

    def top_expensive(self, n: int = TOP_N_SUMMARY) -> List[Dict[str, object]]:
        return self.rows(sort="tokens")[:n]


SORT_KEYS = ("tokens", "credits", "latency_p95_ms", "latency_p50_ms", "tool_calls", "retries", "count")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent metrics efficiency")
    parser.add_argument("--by", choices=["task_type"], default="task_type")
    parser.add_argument("--sort", choices=SORT_KEYS, default="tokens")
    parser.add_argument(
        "--budget",
        action="store_true",
        help="flag task types whose p95 exceeds the configured ceiling",
    )
    parser.add_argument(
        "--budget-ceiling-ms",
        type=float,
        default=None,
        help=f"p95 ceiling in ms (default: ${BUDGET_CEILING_MS_ENV} or {DEFAULT_BUDGET_CEILING_MS})",
    )
    parser.add_argument("--json", action="store_true")
    return parser


def cmd_efficiency(argv: Sequence[str], tracker: EfficiencyTracker) -> int:
    args = build_parser().parse_args(list(argv))
    ceiling = args.budget_ceiling_ms if args.budget else None
    rows = tracker.rows(sort=args.sort)
    if args.budget:
        flagged = [r for r in rows if r["over_budget"]]
        if args.json:
            print(json.dumps({"rows": rows, "over_budget": flagged}, indent=2))
        else:
            for row in rows:
                mark = " !OVER-BUDGET" if row["over_budget"] else ""
                print(
                    f"{row['task_type']:<24} n={row['count']:<5} "
                    f"p50={row['latency_p50_ms']}ms p95={row['latency_p95_ms']}ms "
                    f"tokens={row['tokens']} credits={row['credits']} "
                    f"tools={row['tool_calls']} retries={row['retries']}{mark}"
                )
        return 1 if flagged else 0
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            print(
                f"{row['task_type']:<24} n={row['count']:<5} "
                f"p50={row['latency_p50_ms']}ms p95={row['latency_p95_ms']}ms "
                f"tokens={row['tokens']} credits={row['credits']} "
                f"tools={row['tool_calls']} retries={row['retries']}"
            )
    return 0


def daily_summary_section(tracker: EfficiencyTracker, n: int = TOP_N_SUMMARY) -> str:
    """Top-N most expensive task types, wired into the daily summary output."""
    top = tracker.top_expensive(n)
    if not top:
        return "Top task types by spend: none recorded.\n"
    lines = [f"Top {len(top)} task types by spend:"]
    for i, row in enumerate(top, start=1):
        lines.append(
            f"  {i}. {row['task_type']}: {row['tokens']} tokens, "
            f"{row['credits']} credits, p95 {row['latency_p95_ms']}ms"
        )
    return "\n".join(lines) + "\n"


def render_daily_summary(tracker: EfficiencyTracker) -> str:
    return daily_summary_section(tracker)
```