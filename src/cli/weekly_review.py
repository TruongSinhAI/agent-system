```python
#!/usr/bin/env python3
"""review --weekly / review --golden

Compounding-report generator and golden-signature regression harness.

`review --weekly`
    Builds reports/weekly_<date>.md containing:
      1. Top 10 task signatures by volume
      2. Top 10 task signatures by cost
      3. Degraded-outcome breakdown by reason code
      4. KB growth (added, hit_count>0, dead for 14 days)
      5. Diff of new signatures introduced this week
    Then prints a 5-line summary to stdout.

`review --golden`
    Replays the 20 highest-volume signatures against the current build and
    reports regressions before they reach production.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

REPORT_DIR = Path("reports")
DEAD_AFTER_DAYS = 14
GOLDEN_TOP_N = 20
TOP_N = 10

DEGRADED_STATES = {"degraded", "failed", "timeout", "partial", "retried"}


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------


@dataclass
class Task:
    id: str
    signature: str
    ts: datetime
    cost: float
    outcome: str
    reason_code: str | None = None


@dataclass
class KBEntry:
    key: str
    created_at: datetime
    hit_count: int
    last_hit_at: datetime | None = None


@dataclass
class Report:
    date: str
    volume_top: list[tuple[str, int]]
    cost_top: list[tuple[str, float]]
    degraded: list[tuple[str, int]]
    kb_added: int
    kb_hit: int
    kb_dead: list[str]
    new_signatures: list[str]
    totals: dict = field(default_factory=dict)


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------


def _parse_ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def load_tasks(path: Path) -> list[Task]:
    tasks: list[Task] = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            tasks.append(
                Task(
                    id=row["id"],
                    signature=row["signature"],
                    ts=_parse_ts(row["ts"]),
                    cost=float(row.get("cost", 0.0)),
                    outcome=row.get("outcome", "ok"),
                    reason_code=row.get("reason_code"),
                )
            )
    return tasks


def load_kb(path: Path) -> list[KBEntry]:
    entries: list[KBEntry] = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            last_hit = row.get("last_hit_at")
            entries.append(
                KBEntry(
                    key=row["key"],
                    created_at=_parse_ts(row["created_at"]),
                    hit_count=int(row.get("hit_count", 0)),
                    last_hit_at=_parse_ts(last_hit) if last_hit else None,
                )
            )
    return entries


# --------------------------------------------------------------------------
# analysis
# --------------------------------------------------------------------------


def top_by_volume(tasks: Sequence[Task], n: int = TOP_N) -> list[tuple[str, int]]:
    counts = Counter(t.signature for t in tasks)
    return counts.most_common(n)


def top_by_cost(tasks: Sequence[Task], n: int = TOP_N) -> list[tuple[str, float]]:
    costs: dict[str, float] = defaultdict(float)
    for t in tasks:
        costs[t.signature] += t.cost
    return sorted(costs.items(), key=lambda kv: kv[1], reverse=True)[:n]


def degraded_breakdown(tasks: Sequence[Task]) -> list[tuple[str, int]]:
    reasons: Counter[str] = Counter()
    for t in tasks:
        if t.outcome in DEGRADED_STATES:
            reasons[t.reason_code or "unattributed"] += 1
    return reasons.most_common()


def kb_growth(
    entries: Sequence[KBEntry], week_start: datetime, now: datetime
) -> tuple[int, int, list[str]]:
    added = sum(1 for e in entries if e.created_at >= week_start)
    hit = sum(1 for e in entries if e.hit_count > 0)
    cutoff = now - timedelta(days=DEAD_AFTER_DAYS)
    dead = [
        e.key
        for e in entries
        if e.hit_count == 0
        or (e.last_hit_at is not None and e.last_hit_at < cutoff)
    ]
    return added, hit, dead


def new_signatures(
    tasks: Sequence[Task], week_start: datetime, prior: set[str]
) -> list[str]:
    seen = {t.signature for t in tasks if t.ts >= week_start}
    return sorted(seen - prior)


def build_report(
    tasks: Sequence[Task],
    entries: Sequence[KBEntry],
    prior_signatures: set[str],
    now: datetime | None = None,
) -> Report:
    now = now or datetime.now(timezone.utc)
    week_start = now - timedelta(days=7)
    window = [t for t in tasks if t.ts >= week_start]
    return Report(
        date=now.strftime("%Y-%m-%d"),
        volume_top=top_by_volume(window),
        cost_top=top_by_cost(window),
        degraded=degraded_breakdown(window),
        kb_added=kb_growth(entries, week_start, now)[0],
        kb_hit=kb_growth(entries, week_start, now)[1],
        kb_dead=kb_growth(entries, week_start, now)[2],
        new_signatures=new_signatures(window, week_start, prior_signatures),
        totals={
            "tasks": len(window),
            "cost": sum(t.cost for t in window),
            "degraded": sum(1 for t in window if t.outcome in DEGRADED_STATES),
        },
    )


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def render(report: Report) -> str:
    out: list[str] = []
    out.append(f"# Weekly Compounding Report — {report.date}\n")

    out.append("## Top 10 signatures by volume\n")
    out.append("| # | signature | tasks |")
    out.append("|---|-----------|-------|")
    for i, (sig, n) in enumerate(report.volume_top, 1):
        out.append(f"| {i} | `{sig}` | {n} |")

    out.append("\n## Top 10 signatures by cost\n")
    out.append("| # | signature | cost |")
    out.append("|---|-----------|------|")
    for i, (sig, c) in enumerate(report.cost_top, 1):
        out.append(f"| {i} | `{sig}` | {c:.4f} |")

    out.append("\n## Degraded outcomes by reason code\n")
    out.append("| reason code | count |")
    out.append("|-------------|-------|")
    for reason, n in report.degraded:
        out.append(f"| {reason} | {n} |")

    out.append("\n## KB growth\n")
    out.append(f"- entries added this week: {report.kb_added}")
    out.append(f"- entries with hit_count>0: {report.kb_hit}")
    out.append(f"- dead entries (hit_count==0 for {DEAD_AFTER_DAYS}d): {len(report.kb_dead)}")
    for key in report.kb_dead:
        out.append(f"  - `{key}`")

    out.append("\n## New signatures this week\n")
    if report.new_signatures:
        for sig in report.new_signatures:
            out.append(f"- `{sig}`")
    else:
        out.append("- none")

    out.append("\n## Tot