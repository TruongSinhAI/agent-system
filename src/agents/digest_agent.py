"""Scheduled digest agent: `cli digest --weekly`.

Reads the last 7 days of traces, the quality report and the KB stats, then emits a
markdown digest containing:

  * top 5 repeated task patterns (candidates for a dedicated tool or cached template)
  * p95 latency regressions vs the prior week
  * cost per task type
  * 3 ranked recommendations, each carrying a `target_file`

Output is appended to `reports/digest-YYYY-WW.md` and diffed against the previous
week's digest so that regressions are flagged inline.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
TRACE_DIR = REPO_ROOT / "traces"
QUALITY_REPORT = REPO_ROOT / "quality" / "report.json"
KB_STATS = REPO_ROOT / "kb" / "stats.json"
REPORT_DIR = REPO_ROOT / "reports"

WINDOW_DAYS = 7
TOP_PATTERNS = 5
RECOMMENDATIONS = 3
P95_REGRESSION_THRESHOLD = 0.15  # 15% slower p95 counts as a regression
COST_WEIGHT = 0.5
PATTERN_WEIGHT = 0.3
QUALITY_WEIGHT = 0.2


# --------------------------------------------------------------------------- #
# models
# --------------------------------------------------------------------------- #
@dataclass
class Span:
    ts: datetime
    task_type: str
    pattern: str
    latency_ms: float
    cost_usd: float
    ok: bool
    raw: dict = field(default_factory=dict)

    @classmethod
    def parse(cls, obj: dict) -> "Span":
        ts = obj.get("ts") or obj.get("timestamp")
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if ts is None:
            ts = datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return cls(
            ts=ts,
            task_type=str(obj.get("task_type") or obj.get("task") or "unknown"),
            pattern=str(obj.get("pattern") or normalize_pattern(obj)),
            latency_ms=float(obj.get("latency_ms") or obj.get("duration_ms") or 0.0),
            cost_usd=float(obj.get("cost_usd") or obj.get("cost") or 0.0),
            ok=bool(obj.get("ok", obj.get("success", True))),
            raw=obj,
        )


@dataclass
class PatternStat:
    pattern: str
    count: int
    p95_ms: float
    cost_usd: float
    failure_rate: float


@dataclass
class TaskCost:
    task_type: str
    count: int
    cost_usd: float
    mean_ms: float


# --------------------------------------------------------------------------- #
# io
# --------------------------------------------------------------------------- #
def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def iter_traces(since: datetime) -> Iterator[Span]:
    if not TRACE_DIR.exists():
        return
    for path in sorted(TRACE_DIR.rglob("*.json*")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            span = Span.parse(obj)
            if span.ts >= since:
                yield span


def normalize_pattern(obj: dict) -> str:
    raw = str(obj.get("prompt") or obj.get("command") or obj.get("tool") or "unknown")
    raw = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", raw)
    raw = re.sub(r"\b\d+(\.\d+)?\b", "<n>", raw)
    raw = re.sub(r"/[\w./-]+", "<path>", raw)
    return " ".join(raw.split())[:120].lower()


def p95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return ordered[idx]


# --------------------------------------------------------------------------- #
# aggregation
# --------------------------------------------------------------------------- #
def aggregate(spans: Iterable[Span]) -> dict:
    by_pattern: dict[str, list[Span]] = defaultdict(list)
    by_task: dict[str, list[Span]] = defaultdict(list)
    for span in spans:
        by_pattern[span.pattern].append(span)
        by_task[span.task_type].append(span)

    patterns = [
        PatternStat(
            pattern=pattern,
            count=len(group),
            p95_ms=p95([s.latency_ms for s in group]),
            cost_usd=sum(s.cost_usd for s in group),
            failure_rate=sum(0 if s.ok else 1 for s in group) / len(group),
        )
        for pattern, group in by_pattern.items()
    ]
    patterns.sort(key=lambda p: (p.count, p.cost_usd), reverse=True)

    costs = [
        TaskCost(
            task_type=task,
            count=len(group),
            cost_usd=sum(s.cost_usd for s in group),
            mean_ms=statistics.fmean([s.latency_ms for s in group]) if group else 0.0,
        )
        for task, group in by_task.items()
    ]
    costs.sort(key=lambda c: c.cost_usd, reverse=True)

    return {
        "patterns": patterns,
        "costs": costs,
        "total_cost": sum(c.cost_usd for c in costs),
        "total_spans": sum(c.count for c in costs),
    }


def latency_regressions(current: Sequence[PatternStat],
                       prior: Sequence[PatternStat]) -> list[tuple[str, float, float]]:
    prior_map = {p.pattern: p.p95_ms for p in prior}
    out = []
    for stat in current:
        base = prior_map.get(stat.pattern)
        if not base or base <= 0:
            continue
        delta = (stat.p95_ms - base) / base
        if delta >= P95_REGRESSION_THRESHOLD:
            out.append((stat.pattern, base, stat.p95_ms))
    out.sort(key=lambda row: (row[2] - row[1]) / row[1], reverse=True)
    return out


def rank_recommendations(agg: dict, regressions: list, quality: dict,
                         kb: dict) -> list[dict]:
    scored: list[dict] = []
    for stat in agg["patterns"][:TOP_PATTERNS]:
        score = (
            PATTERN_WEIGHT * min(1.0, stat.count / max(1, agg["total_spans"]))
            + COST_WEIGHT * min(1.0, stat.cost_usd / max(0.01, agg["total_cost"]))
            + QUALITY_WEIGHT * stat.failure_rate
        )
        scored.append({
            "kind": "pattern",
            "key": stat.pattern,
            "score": round(score, 4),
            "target_file": f"tools/templates/{slug(stat.pattern)}.py",
            "why": (f"{stat.count} occurrences, ${stat.cost_usd:.4f} spent, "
                    f"p95 {stat.p95_ms:.0f}ms"),
        })
    for pattern, base, now in regressions[: