```python
#!/usr/bin/env python3
"""
near_miss_analyst.py — nightly 'near-miss analyst' agent.

Reads the day's task log, finds tasks that *succeeded* but were inefficient,
and reports them.

Inefficiency triggers (any one is enough):
  1. retry_count > 0
  2. tool_call_count > 2 x median(tool_call_count) for that task_type
  3. duration_s     > 3 x p95(duration_s) for that task_type

Outputs:
  reports/near_misses_YYYY-MM-DD.md   — human-readable findings for the day
  knowledge/curated/anti_patterns.md  — candidate rules appended for human approval

Exit codes: 0 ok, 1 fatal error, 2 no log / nothing to do.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

TOOL_CALL_MULTIPLIER = 2.0      # tool_call_count > 2 x median
DURATION_P95_MULTIPLIER = 3.0   # duration_s > 3 x p95
MIN_SAMPLES_FOR_BASELINE = 5    # below this, skip statistical triggers
REPORT_DIR = Path("reports")
ANTI_PATTERNS_PATH = Path("knowledge/curated/anti_patterns.md")
LOG_TZ = timezone.utc


@dataclass(frozen=True)
class Thresholds:
    tool_call_multiplier: float = TOOL_CALL_MULTIPLIER
    duration_p95_multiplier: float = DURATION_P95_MULTIPLIER
    min_samples: int = MIN_SAMPLES_FOR_BASELINE


@dataclass
class Task:
    task_id: str
    task_type: str
    started_at: datetime
    duration_s: float
    tool_call_count: int
    retry_count: int
    succeeded: bool
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class Finding:
    task: Task
    triggers: list[str]
    metrics: dict[str, float]

    @property
    def score(self) -> int:
        return len(self.triggers)


# --------------------------------------------------------------------------
# Log parsing
# --------------------------------------------------------------------------

def _parse_ts(value: str) -> datetime:
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    return dt if dt.tzinfo else dt.replace(tzinfo=LOG_TZ)


def iter_log(path: Path) -> Iterator[Task]:
    """Stream JSONL task records; skip malformed lines rather than dying."""
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                print(f"[warn] {path}:{lineno}: bad JSON, skipped", file=sys.stderr)
                continue
            try:
                yield Task(
                    task_id=str(rec.get("task_id") or rec.get("id") or f"line-{lineno}"),
                    task_type=str(rec.get("task_type") or "unknown"),
                    started_at=_parse_ts(rec.get("started_at") or rec.get("ts")),
                    duration_s=float(rec.get("duration_s", rec.get("duration", 0.0)) or 0.0),
                    tool_call_count=int(rec.get("tool_call_count", 0) or 0),
                    retry_count=int(rec.get("retry_count", 0) or 0),
                    succeeded=bool(rec.get("succeeded", rec.get("ok", False))),
                    raw=rec,
                )
            except (KeyError, TypeError, ValueError) as exc:
                print(f"[warn] {path}:{lineno}: {exc}, skipped", file=sys.stderr)


def select_day(tasks: Iterable[Task], day: date) -> list[Task]:
    return [t for t in tasks if t.started_at.astimezone(LOG_TZ).date() == day]


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------

def _median(values: Sequence[float]) -> float:
    return statistics.median(values) if values else 0.0


def _p95(values: Sequence[float]) -> float:
    """Nearest-rank p95; good enough for alerting, no numpy needed."""
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round(0.95 * (len(s) - 1)))))
    return s[k]


def build_baselines(tasks: Sequence[Task]) -> dict[str, dict[str, float]]:
    by_type: dict[str, list[Task]] = defaultdict(list)
    for t in tasks:
        by_type[t.task_type].append(t)
    baselines: dict[str, dict[str, float]] = {}
    for ttype, group in by_type.items():
        baselines[ttype] = {
            "n": float(len(group)),
            "median_tool_calls": _median([g.tool_call_count for g in group]),
            "p95_duration": _p95([g.duration_s for g in group]),
        }
    return baselines


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------

def detect(tasks: Sequence[Task], baselines: dict[str, dict[str, float]],
           thresholds: Thresholds) -> list[Finding]:
    findings: list[Finding] = []
    for t in tasks:
        if not t.succeeded:
            continue  # failures belong to the failure analyst, not this one
        b = baselines.get(t.task_type, {})
        triggers: list[str] = []
        metrics: dict[str, float] = {}

        if t.retry_count > 0:
            triggers.append(f"retry_count={t.retry_count} > 0")

        if b.get("n", 0.0) >= thresholds.min_samples:
            med = b["median_tool_calls"]
            if med > 0 and t.tool_call_count > thresholds.tool_call_multiplier * med:
                triggers.append(
                    f"tool_call_count={t.tool_call_count} > "
                    f"{thresholds.tool_call_multiplier:g}x median ({med:g})"
                )
                metrics["tool_calls_vs_median"] = round(t.tool_call_count / med, 2)
            p95 = b["p95_duration"]
            if p95 > 0 and t.duration_s > thresholds.duration_p95_multiplier * p95:
                triggers.append(
                    f"duration_s={t.duration_s:.1f} > "
                    f"{thresholds.duration_p95_multiplier:g}x p95 ({p95:.1f})"
                )
                metrics["duration_vs_p95"] = round(t.duration_s / p95, 2)

        if triggers:
            findings.append(Finding(t, triggers, metrics))

    findings.sort(key=lambda f: (-f.score, -f.task.duration_s))
    return findings


# --------------------------------------------------------------------------
# Candidate rules
# --------------------------------------------------------------------------

def candidate_rules(findings: Sequence[Finding]) -> list[dict]:
    """Collapse findings into de-dupable candidate anti-pattern rules."""
    by_type: dict[str, list[Finding]] = defaultdict(list)
    for f in findings:
        by_type[f.task.task_type].append(f)

    rules: list[dict] = []
    for ttype, group in by_type.items():
        retried = [f for f in group if f.task.retry_count > 0]
        if retried:
            rules.append({
                "task_type": ttype,
                "kind": "retry",
                "condition": "retry_count > 0",
                "evidence": len(retried),
                "suggestion": (
                    f"For task_type={ttype}, treat any retry as a near-miss and "
                    f"surface the retried step for review