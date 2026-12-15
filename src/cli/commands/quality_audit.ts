```python
"""agent quality-audit

Scores completed agent tasks on dimensions the current 100% success metric
hides:

  1. step efficiency      = minimal_plausible_steps / actual_steps
  2. retry-within-task    = count of intra-task retries (replans / re-runs)
  3. token cost percentile= rank of token spend vs. same task_type cohort
  4. output validation    = pass rate from a cheap LLM-as-judge on a 10% sample

Emits a markdown table to stdout plus a JSON report at
reports/quality_audit_<date>.json and exits non-zero when the median step
efficiency across the audited cohort is below 0.70.

Usage:
    agent quality-audit [--last 7d] [--task-type X] [--json-only] [--floor 0.7]
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_WINDOW = "7d"
EFFICIENCY_FLOOR = 0.70
JUDGE_SAMPLE_RATE = 0.10
JUDGE_MODEL = "cheap-judge"
REPORT_DIR = Path("reports")
TASKS_STORE = Path(os.environ.get("AGENT_TASKS", "data/tasks.jsonl"))

# Lower bound on "what a competent run would have taken", per task_type.
# Used when a task record does not carry an explicit minimal_plausible_steps.
MINIMAL_STEPS_BY_TYPE: dict[str, int] = {
    "code_fix": 3,
    "refactor": 4,
    "research": 5,
    "summarize": 2,
    "deploy": 4,
    "triage": 2,
    "default": 3,
}

EXIT_OK = 0
EXIT_BELOW_FLOOR = 1
EXIT_ERROR = 2


# --------------------------------------------------------------------------
# Window parsing
# --------------------------------------------------------------------------

_UNIT_SECONDS = {"h": 3600, "d": 86400, "w": 604800, "m": 2592000}


def parse_window(spec: str, now: datetime | None = None) -> datetime:
    """Parse '7d' / '24h' / '2w' / '30m' into an inclusive lower-bound datetime."""
    now = now or datetime.now(timezone.utc)
    spec = (spec or "").strip().lower()
    if not spec:
        spec = DEFAULT_WINDOW
    unit = spec[-1]
    if unit not in _UNIT_SECONDS:
        raise ValueError(f"unsupported window unit in {spec!r}")
    try:
        amount = int(spec[:-1])
    except ValueError as exc:
        raise ValueError(f"unsupported window {spec!r}") from exc
    return now - timedelta(seconds=amount * _UNIT_SECONDS[unit])


# --------------------------------------------------------------------------
# Task model
# --------------------------------------------------------------------------


@dataclass
class Task:
    task_id: str
    task_type: str
    started_at: datetime
    actual_steps: int
    token_cost: int
    retries: int = 0
    minimal_plausible_steps: int | None = None
    output: str = ""
    success: bool = True


@dataclass
class TaskScore:
    task_id: str
    task_type: str
    efficiency: float
    minimal_plausible_steps: int
    actual_steps: int
    retries: int
    token_cost: int
    token_percentile: float
    judged: bool
    judge_passed: bool | None = None
    judge_score: float | None = None


@dataclass
class AuditReport:
    generated_at: str
    window: str
    since: str
    task_type: str | None
    cohort_size: int
    judged_sample_size: int
    median_efficiency: float
    mean_efficiency: float
    median_retries: float
    median_token_percentile: float
    validation_pass_rate: float | None
    efficiency_floor: float
    below_floor: bool
    tasks: list[TaskScore] = field(default_factory=list)


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def _parse_ts(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.fromtimestamp(0, timezone.utc)


def load_tasks(
    since: datetime, task_type: str | None, path: Path = TASKS_STORE
) -> list[Task]:
    if not path.exists():
        return []
    out: list[Task] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            started = _parse_ts(str(rec.get("started_at", "")))
            if started < since:
                continue
            tt = str(rec.get("task_type", "default"))
            if task_type and tt != task_type:
                continue
            if not rec.get("completed", True):
                continue
            out.append(
                Task(
                    task_id=str(rec.get("task_id", "?")),
                    task_type=tt,
                    started_at=started,
                    actual_steps=int(rec.get("actual_steps", 0)),
                    token_cost=int(rec.get("token_cost", 0)),
                    retries=int(rec.get("retries", 0)),
                    minimal_plausible_steps=rec.get("minimal_plausible_steps"),
                    output=str(rec.get("output", "")),
                    success=bool(rec.get("success", True)),
                )
            )
    return out


# --------------------------------------------------------------------------
# Dimension 1 & 2: step efficiency + retries
# --------------------------------------------------------------------------


def minimal_plausible_steps(task: Task) -> int:
    if task.minimal_plausible_steps:
        return max(1, task.minimal_plausible_steps)
    return MINIMAL_STEPS_BY_TYPE.get(task.task_type, MINIMAL_STEPS_BY_TYPE["default"])


def step_efficiency(task: Task) -> float:
    if task.actual_steps <= 0:
        return 0.0
    return min(1.0, minimal_plausible_steps(task) / task.actual_steps)


# --------------------------------------------------------------------------
# Dimension 3: token cost percentile within task_type cohort
# --------------------------------------------------------------------------


def token_percentiles(tasks: Sequence[Task]) -> dict[str, float]:
    """Map task_id -> percentile rank (0-100) of token cost within its type."""
    by_type: dict[str, list[Task]] = {}
   