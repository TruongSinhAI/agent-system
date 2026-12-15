```python
#!/usr/bin/env python3
"""
Golden-task replay harness.

`replay --last 7d --sample 50`
  1. selects up to 50 representative *successful* tasks recorded in the last 7 days
  2. re-executes each of them in a sandbox against the *current* prompts / rules / models
  3. diffs the replayed output and duration against the recorded baseline
  4. fails the run on output drift or on a >30% latency regression
  5. writes results to reports/regression_<date>.json
  6. emits a `replay status` line for the daily dashboard

Usage:
    replay --last 7d --sample 50
    replay --last 14d --sample 200 --baseline reports/baseline.json
    replay status
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parent
TASKS_DIR = REPO_ROOT / "tasks"
BASELINE_PATH = REPO_ROOT / "reports" / "baseline.json"
REPORTS_DIR = REPO_ROOT / "reports"
DASHBOARD_PATH = REPO_ROOT / "reports" / "dashboard.md"

DEFAULT_WINDOW = "7d"
DEFAULT_SAMPLE = 50
LATENCY_REGRESSION_THRESHOLD = 0.30          # >30% slower than baseline => fail
OUTPUT_SIMILARITY_THRESHOLD = 0.98           # <98% similarity => output drift
SANDBOX_TIMEOUT_S = 300
SANDBOX_MEMORY_LIMIT_MB = 2048
SANDBOX_CPU_LIMIT = 2
SEED = 20240517

DURATION_FIELDS = ("duration_ms", "latency_ms", "wall_ms")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def parse_window(spec: str) -> dt.timedelta:
    """Parse a window spec such as '7d', '24h', '30m' into a timedelta."""
    spec = spec.strip().lower()
    if not spec:
        raise ValueError("empty window spec")
    unit = spec[-1]
    try:
        amount = int(spec[:-1])
    except ValueError:
        raise ValueError(f"cannot parse window spec: {spec!r}") from None
    multipliers = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
    if unit not in multipliers:
        raise ValueError(f"unknown window unit in {spec!r} (use m/h/d/w)")
    return dt.timedelta(seconds=amount * multipliers[unit])


def parse_timestamp(value: str) -> dt.datetime:
    value = value.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    ts = dt.datetime.fromisoformat(value)
    return ts if ts.tzinfo else ts.replace(tzinfo=dt.timezone.utc)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iter_json_lines(path: Path) -> Iterator[dict]:
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"warn: {path}:{lineno}: skipping malformed record ({exc})",
                      file=sys.stderr)


# --------------------------------------------------------------------------- #
# Task selection
# --------------------------------------------------------------------------- #

@dataclass
class Task:
    task_id: str
    recorded_at: dt.datetime
    prompt: str
    model: str
    rules: list[str]
    expected_output: str
    baseline_duration_ms: float
    tags: list[str] = field(default_factory=list)

    @staticmethod
    def from_record(rec: dict) -> "Task":
        ts = rec.get("timestamp") or rec.get("recorded_at")
        recorded_at = parse_timestamp(ts) if ts else now_utc()
        duration = next(
            (float(rec[k]) for k in DURATION_FIELDS if rec.get(k) is not None), 0.0
        )
        return Task(
            task_id=str(rec["task_id"]),
            recorded_at=recorded_at,
            prompt=rec.get("prompt", ""),
            model=rec.get("model", ""),
            rules=list(rec.get("rules", [])),
            expected_output=rec.get("output", ""),
            baseline_duration_ms=duration,
            tags=list(rec.get("tags", [])),
        )


def load_recorded_tasks(tasks_dir: Path = TASKS_DIR) -> Iterator[Task]:
    """Yield every recorded task from the task log directory (newest last)."""
    if not tasks_dir.is_dir():
        return
    for path in sorted(tasks_dir.glob("*.jsonl")):
        for rec in iter_json_lines(path):
            if rec.get("status") and rec["status"] != "success":
                continue  # only successful tasks are golden
            if rec.get("task_id") is None:
                continue
            yield Task.from_record(rec)


def representative_sample(tasks: Sequence[Task], sample: int, rng: random.Random) -> list[Task]:
    """
    Pick `sample` representative tasks.

    Stratify by model so that every model in the window is covered, then fill the
    remainder with a deterministic random sample of the rest.
    """
    if sample <= 0 or len(tasks) <= sample:
        return list(tasks)

    by_model: dict[str, list[Task]] = {}
    for t in tasks:
        by_model.setdefault(t.model or "<default>", []).append(t)

    picked: list[Task] = []
    seen: set[str] = set()

    # Round-robin across models to guarantee coverage.
    buckets = [sorted(v, key=lambda t: t.recorded_at) for v in by_model.values()]
    while len(picked) < sample and any(buckets):
        for bucket in buckets:
            if not bucket or len(picked) >= sample:
                continue
            task = bucket.pop()
            if task.task_id in seen:
                continue
            seen.add(task.task_id)
            picked.append(task)

    remaining = [t for t in tasks if t.task_id not in seen]
    rng.shuffle(remaining)
    for task in remaining:
        if len(picked) >= sample:
            break
        picked.append(task)

    return sorted(picked, key=lambda t: t.recorded_at)


# --------------------------------------------------------------------------- #
# Sandbox execution
# --------------------------------------------------------------------------- #

@dataclass
class SandboxResult:
    output: str
    duration_ms: float
    exit_code: int
    timed_out: bool = False
    error: str | None = None


def sandbox_env() -> dict[str, str]:
    env = dict(os.environ)
    env["REPLAY_SANDBOX"] = "1"
    env["REPLAY_SEED"] = str(SEED)
    env["REPLAY_MODEL"] = env.get("REPLAY_MODEL", "current")
    return env


def run_in_sandbox(task: Task, workspace: Path) -> SandboxResult:
    """
    Re-execute a golden task in an isolated workspace against current
    prompts/rules/models.
    """
    case_dir = workspace / task.task_id
    case_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "task_id": task.task_id,
        "prompt": task.prompt,
        "rules": task.rules,
        "model": task.model,
        "seed": SEED,
    }
    (case_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf