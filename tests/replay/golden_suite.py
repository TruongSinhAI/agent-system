"""Golden-task replay harness.

Samples 20 representative tasks per day from the task log, stores each task's
input plus a hashed output signature under ``tests/replay/fixtures/``, and
re-executes them against the current prompt/config to report diffs in output
signature, duration, and token count.

Usage::

    python replay.py sample --days 7            # collect fixtures from the task log
    python replay.py run [--suite golden]       # replay fixtures, report diffs
    python replay.py baseline --set              # re-baseline intentionally

CI: run ``python replay.py run --suite golden`` on any change to ``prompts/``
or ``rules/``; a non-zero exit means a signature, duration, or token-count
regression. Re-baseline with ``python replay.py baseline --set`` when the
change is intended.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import random
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

REPO_ROOT = Path(__file__).resolve().parent
FIXTURES_DIR = REPO_ROOT / "tests" / "replay" / "fixtures"
BASELINE_PATH = FIXTURES_DIR / "baseline.json"
TASK_LOG = Path(os.environ.get("TASK_LOG", REPO_ROOT / "logs" / "tasks.jsonl"))
SAMPLES_PER_DAY = 20
DURATION_TOLERANCE_PCT = 25.0
TOKEN_TOLERANCE_PCT = 10.0
DEFAULT_RUNNER = "app.replay:run_task"


@dataclass
class Task:
    id: str
    day: str
    input: dict[str, Any]
    signature: str
    duration_ms: float
    tokens: int


@dataclass
class Diff:
    task_id: str
    field: str
    before: Any
    after: Any


def signature_of(output: str) -> str:
    normalized = " ".join(output.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def load_tasks(log_path: Path = TASK_LOG) -> list[Task]:
    if not log_path.exists():
        return []
    tasks: list[Task] = []
    with log_path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            tasks.append(
                Task(
                    id=record["id"],
                    day=record["day"],
                    input=record["input"],
                    signature=signature_of(record.get("output", "")),
                    duration_ms=float(record.get("duration_ms", 0.0)),
                    tokens=int(record.get("tokens", 0)),
                )
            )
    return tasks


def sample_days(tasks: Iterable[Task], days: int, today: date | None = None) -> list[str]:
    today = today or date.today()
    return [(today - timedelta(days=i)).isoformat() for i in range(days)]


def sample_representative(tasks: list[Task], days: int) -> list[Task]:
    """Deterministically pick SAMPLES_PER_DAY tasks per day, spread across the day's set."""
    picked: list[Task] = []
    for day in sample_days(tasks, days):
        pool = sorted((t for t in tasks if t.day == day), key=lambda t: t.id)
        if not pool:
            continue
        rng = random.Random(f"golden:{day}")
        if len(pool) <= SAMPLES_PER_DAY:
            picked.extend(pool)
            continue
        stride = len(pool) / SAMPLES_PER_DAY
        picked.extend(pool[int(i * stride)] for i in range(SAMPLES_PER_DAY))
    return picked


def write_fixtures(tasks: list[Task]) -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    for task in tasks:
        payload = {
            "id": task.id,
            "day": task.day,
            "input": task.input,
            "signature": task.signature,
            "duration_ms": task.duration_ms,
            "tokens": task.tokens,
        }
        path = FIXTURES_DIR / f"{task.id}.json"
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_fixtures() -> list[Task]:
    if not FIXTURES_DIR.exists():
        return []
    tasks = []
    for path in sorted(FIXTURES_DIR.glob("*.json")):
        if path.name == "baseline.json":
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        tasks.append(
            Task(
                id=payload["id"],
                day=payload["day"],
                input=payload["input"],
                signature=payload["signature"],
                duration_ms=payload["duration_ms"],
                tokens=payload["tokens"],
            )
        )
    return tasks


def load_baseline() -> dict[str, dict[str, Any]]:
    if not BASELINE_PATH.exists():
        return {}
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def write_baseline(tasks: list[Task]) -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        task.id: {
            "signature": task.signature,
            "duration_ms": task.duration_ms,
            "tokens": task.tokens,
        }
        for task in tasks
    }
    BASELINE_PATH.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def resolve_runner(spec: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    module_name, _, attr = spec.partition(":")
    module = importlib.import_module(module_name)
    return getattr(module, attr or "run_task")


def pct_diff(before: float, after: float) -> float:
    if before == 0:
        return 0.0 if after == 0 else float("inf")
    return abs(after - before) / before * 100.0


def compare(task: Task, result: dict[str, Any], baseline: dict[str, Any] | None) -> list[Diff]:
    diffs: list[Diff] = []
    expected_sig = (baseline or {}).get("signature", task.signature)
    new_sig = signature_of(result.get("output", ""))
    if new_sig != expected_sig:
        diffs.append(Diff(task.id, "signature", expected_sig, new_sig))

    expected_ms = (baseline or {}).get("duration_ms", task.duration_ms)
    new_ms = float(result.get("duration_ms", 0.0))
    if pct_diff(expected_ms, new_ms) > DURATION_TOLERANCE_PCT