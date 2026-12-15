```python
"""`sys analyze` — daily digest generator for the sys CLI.

Produces:
  * a stdout table
  * a markdown file at reports/digest-YYYY-MM-DD.md

Covers:
  * task count and success / suspect / fail split
  * latency p50 / p95 / p99 per top-10 task signatures
  * token cost total and per-task average
  * KB entry count and delta vs. yesterday
  * top-5 most-repeated task signatures (automation candidates)
  * a "no-data warnings" section that fires when any metric has an
    unexplained zero or a perfect 100%

Flags:
  --window 7d|30d   digest window (default 1d)
  --json            emit machine-readable JSON for external dashboards
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

REPORT_DIR = os.path.join("reports")
WINDOWS = {"1d": 1, "7d": 7, "30d": 30}
TOP_SIGNATURES = 10
TOP_CANDIDATES = 5


# --------------------------------------------------------------------------- #
# data access (override in tests / swap for the real store)
# --------------------------------------------------------------------------- #

def load_tasks(window_days: int) -> List[dict]:
    """Return task records for the trailing `window_days` days."""
    from sys.store import tasks  # local import: keeps CLI importable
    cutoff = datetime.utcnow() - timedelta(days=window_days)
    return [t for t in tasks.all() if t["started_at"] >= cutoff]


def load_kb_count() -> int:
    from sys.store import kb
    return len(kb.entries())


def load_kb_count_prev(day_offset: int = 1) -> int:
    from sys.store import kb
    return len(kb.entries(before=datetime.utcnow() - timedelta(days=day_offset)))


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #

@dataclass
class Digest:
    window: str
    generated_at: str
    task_count: int = 0
    status_split: Dict[str, int] = field(default_factory=dict)
    latency_by_signature: Dict[str, Dict[str, float]] = field(default_factory=dict)
    token_total: int = 0
    token_avg: float = 0.0
    kb_entries: int = 0
    kb_delta: int = 0
    automation_candidates: List[Tuple[str, int]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    # -- serialisation ----------------------------------------------------- #
    def to_dict(self) -> dict:
        return {
            "window": self.window,
            "generated_at": self.generated_at,
            "task_count": self.task_count,
            "status_split": self.status_split,
            "latency_by_signature": self.latency_by_signature,
            "token_cost": {"total": self.token_total, "per_task_avg": self.token_avg},
            "kb": {"entries": self.kb_entries, "delta_vs_yesterday": self.kb_delta},
            "automation_candidates": [
                {"signature": s, "repeats": n} for s, n in self.automation_candidates
            ],
            "no_data_warnings": self.warnings,
        }


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    k = (len(ordered) - 1) * pct
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo))


def signature_of(task: dict) -> str:
    return task.get("signature") or task.get("template") or task.get("name") or "<unknown>"


def build_digest(window: str, tasks: Iterable[dict]) -> Digest:
    tasks = list(tasks)
    d = Digest(window=window, generated_at=datetime.utcnow().isoformat(timespec="seconds"))

    d.task_count = len(tasks)
    d.status_split = {
        "success": sum(1 for t in tasks if t.get("status") == "success"),
        "suspect": sum(1 for t in tasks if t.get("status") == "suspect"),
        "fail": sum(1 for t in tasks if t.get("status") == "fail"),
    }

    # latency percentiles per top-10 signature
    by_sig: Dict[str, List[float]] = defaultdict(list)
    for t in tasks:
        if t.get("latency_ms") is not None:
            by_sig[signature_of(t)].append(float(t["latency_ms"]))
    ranked = sorted(by_sig.items(), key=lambda kv: len(kv[1]), reverse=True)[:TOP_SIGNATURES]
    d.latency_by_signature = {
        sig: {
            "p50": round(_percentile(v, 0.50), 2),
            "p95": round(_percentile(v, 0.95), 2),
            "p99": round(_percentile(v, 0.99), 2),
            "n": len(v),
        }
        for sig, v in ranked
    }

    # token cost
    costs = [int(t.get("tokens") or 0) for t in tasks]
    d.token_total = sum(costs)
    d.token_avg = round(d.token_total / len(tasks), 2) if tasks else 0.0

    # KB delta vs. yesterday
    d.kb_entries = load_kb_count()
    d.kb_delta = d.kb_entries - load_kb_count_prev(1)

    # automation candidates
    repeats = Counter(signature_of(t) for t in tasks)
    d.automation_candidates = repeats.most_common(TOP_CANDIDATES)

    d.warnings = _warnings(d)
    return d


def _warnings(d: Digest) -> List[str]:
    w: List[str] = []
    if d.task_count == 0:
        w.append("task_count is 0 for the window — no tasks recorded, all downstream metrics are unexplained zeros.")
    else:
        for status, n in d.status_split.items():
            if n == 0:
                w.append(f"status '{status}' is 0 — verify the classifier is still emitting this bucket.")
        total = max(1, sum(d.status_split.values()))
        for status, n in d.status_split.items():
            if n == total and total > 0:
                w.append(f"status '{status}' is 100% of tasks — a perfect split usually means the other buckets are unmeasured.")
    if d.token_total == 0:
        w.append("token cost total is 0 — token accounting may be disabled or unwired.")
    if d.task_count and d.token_avg == 0:
        w.append("per-task token average is 0 — cost field is likely not populated.")
    if not d.latency_by_signature:
        w.append("no latency samples — latency instrumentation is not reporting.")
    if d.kb_entries == 0:
        w.append("KB entry count is 0 — knowledge base appears empty or unreachable.")
    if d.kb_delta == 0 and d.kb_entries > 0:
        w.append("KB delta vs. yesterday is exactly 0 — no new entries captured, possible ingest stall.")
    for sig, n in d.automation_candidates:
        if d.task_count and n == d.task_count:
            w.append(f"signature '{sig}' repeats on 100% of tasks — perfect repetition, confirm it is not a loop.")
    return w


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #

def