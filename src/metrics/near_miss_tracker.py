```python
#!/usr/bin/env python3
"""kb — task knowledge-base CLI with a near-miss detector.

A *near-miss* is a task that **succeeded** but exhibited at least one
weakness signal.  Because the failure channel is currently blind
(100% success / 0 failures), near-misses are the only usable quality
signal, so they are recorded, ranked and surfaced in the daily report.

Near-miss criteria (each contributes 1 severity point, see SEVERITY):
  1. >= 2 tool calls or retries
  2. wall time > p90 of the task-type baseline
  3. output required post-hoc edit / repair
  4. an error string appeared in stderr but was swallowed by a retry

Persistence: metrics/near_misses.jsonl (one JSON object per line).
CLI:         kb near-misses --days 7 --min-severity 2
Report:      kb report  ->  "105 tasks, 100% success, 14 near-misses"
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

ROOT = Path(os.environ.get("KB_ROOT", Path(__file__).resolve().parent))
METRICS_DIR = ROOT / "metrics"
NEAR_MISS_FILE = METRICS_DIR / "near_misses.jsonl"
TASKS_FILE = METRICS_DIR / "tasks.jsonl"
BASELINE_FILE = METRICS_DIR / "baseline_p90.json"

# --------------------------------------------------------------------------
# severity model
# --------------------------------------------------------------------------

SEVERITY: Dict[str, int] = {
    "tool_call_fanout": 1,      # >= 2 tool calls or retries
    "slow_vs_p90": 1,           # wall time > p90 of task-type baseline
    "post_hoc_repair": 1,       # output needed edit/repair afterwards
    "swallowed_stderr": 1,      # error string in stderr, eaten by a retry
}

MAX_SEVERITY = sum(SEVERITY.values())

ERROR_STRINGS = (
    "error",
    "Error",
    "ERROR",
    "traceback",
    "Traceback",
    "exception",
    "Exception",
    "failed",
    "FAILED",
    "timeout",
    "Timeout",
    "ENOENT",
    "ECONNREFUSED",
    "nonzero exit",
    "exit code",
)


@dataclass
class NearMiss:
    trace_id: str
    task_type: str
    ts: str
    success: bool
    severity: int
    reasons: List[str]
    tool_calls: int
    retries: int
    wall_time_s: float
    p90_s: Optional[float]
    overhead_s: float          # wall_time_s - p90_s when p90 known, else 0.0
    stderr_swallowed: bool
    post_hoc_repair: bool
    notes: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


# --------------------------------------------------------------------------
# detection
# --------------------------------------------------------------------------

def load_baseline() -> Dict[str, float]:
    """p90 wall time per task type.  Falls back to an empty table."""
    if not BASELINE_FILE.exists():
        return {}
    try:
        return json.loads(BASELINE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def save_baseline(table: Dict[str, float]) -> None:
    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    BASELINE_FILE.write_text(json.dumps(table, indent=2, sort_keys=True))


def recompute_baseline(tasks: Iterable[dict]) -> Dict[str, float]:
    """Rebuild p90 wall-time baselines from successful tasks only."""
    buckets: Dict[str, List[float]] = {}
    for t in tasks:
        if not t.get("success"):
            continue
        wt = t.get("wall_time_s")
        if wt is None:
            continue
        buckets.setdefault(t.get("task_type", "unknown"), []).append(float(wt))
    table = {k: round(statistics.quantile(v, 0.9), 3) if len(v) >= 5 else round(max(v), 3)
             for k, v in buckets.items() if v}
    save_baseline(table)
    return table


def stderr_was_swallowed(task: dict) -> bool:
    """True when an error string shows up in stderr but the task still succeeded."""
    if not task.get("success"):
        return False
    stderr = task.get("stderr") or ""
    if not stderr:
        return False
    if any(s in stderr for s in ERROR_STRINGS):
        return True
    return False


def detect_near_miss(task: dict, baseline: Dict[str, float]) -> Optional[NearMiss]:
    """Return a NearMiss if the task succeeded but tripped any criterion."""
    if not task.get("success"):
        return None

    task_type = task.get("task_type", "unknown")
    p90 = baseline.get(task_type)
    wall = float(task.get("wall_time_s") or 0.0)
    tool_calls = int(task.get("tool_calls") or 0)
    retries = int(task.get("retries") or 0)

    reasons: List[str] = []
    if tool_calls >= 2 or retries >= 1:
        reasons.append("tool_call_fanout")
    if p90 is not None and wall > p90:
        reasons.append("slow_vs_p90")
    if task.get("post_hoc_repair") or task.get("repaired"):
        reasons.append("post_hoc_repair")
    if stderr_was_swallowed(task):
        reasons.append("swallowed_stderr")

    if not reasons:
        return None

    return NearMiss(
        trace_id=task.get("trace_id", "?"),
        task_type=task_type,
        ts=task.get("ts") or datetime.now(timezone.utc).isoformat(),
        success=True,
        severity=sum(SEVERITY[r] for r in reasons),
        reasons=reasons,
        tool_calls=tool_calls,
        retries=retries,
        wall_time_s=wall,
        p90_s=p90,
        overhead_s=round(max(0.0, wall - p90), 3) if p90 is not None else 0.0,
        stderr_swallowed=stderr_was_swallowed(task),
        post_hoc_repair=bool(task.get("post_hoc_repair") or task.get("repaired")),
        notes=task.get("notes", ""),
    )


def record_near_misses(tasks: Iterable[dict], baseline: Dict[str, float]) -> List[NearMiss]:
    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    found: List[NearMiss] = []
    seen = _existing_trace_ids()
    with NEAR_MISS_FILE.open("a") as fh:
        for t in tasks:
            nm = detect_near_miss(t, baseline)
            if nm is None or nm.trace_id in seen:
                continue
            seen.add(nm.trace_id)
            found.append(nm)
            fh.write(nm.to_json() + "\n")
    return found


def _existing_trace_ids() -> set:
    if not NEAR_MISS_FILE.exists():
        return set()
    ids = set()
    for line in NEAR_MISS_FILE.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ids.add(json.loads