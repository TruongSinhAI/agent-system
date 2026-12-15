```python
#!/usr/bin/env python3
"""Task runner with an optional synthetic failure injection (chaos) mode.

Chaos mode is strictly a shadow-runner feature: injected failures are recorded
to data/metrics/chaos.jsonl and are never surfaced to end users. It exists to
verify the failure path, the retry logic, and that the RECENT FAILURES section
of the report actually populates.

The failure path is additionally hardened by a synthetic canary task: it runs
daily, intentionally fails once per week inside a sandboxed namespace, and
asserts that (a) the failure is recorded, (b) `recent_failures` populates and
(c) the alert fires. `--dry-run` executes that self-test through the failure
recorder and logs a `failure_path_healthy=true|false` heartbeat, so an empty
RECENT FAILURES section can be told apart from a broken recorder.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Iterator, List, Optional

CHAOS_METRICS_PATH = os.path.join("data", "metrics", "chaos.jsonl")
HEARTBEAT_METRICS_PATH = os.path.join("data", "metrics", "heartbeat.jsonl")
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.05
RECENT_FAILURES_LIMIT = 5
FAILURE_COUNTER_WINDOW_DAYS = 7

CANARY_TASK_ID = "canary-daily"
CANARY_NAMESPACE = "canary-sandbox"
CANARY_INTERVAL_DAYS = 1
CANARY_FAILURE_WEEKDAY = 6  # Sunday: the canary fails once per week
CANARY_ALERT_THRESHOLD = 1


@dataclass
class TaskResult:
    task_id: str
    ok: bool
    attempts: int
    error: Optional[str] = None
    injected: bool = False
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class CanaryReport:
    ran: bool
    failed: bool
    recorded: bool
    recent_failures_populated: bool
    alert_fired: bool
    healthy: bool
    detail: str = ""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def append_chaos_metric(path: str, record: dict) -> None:
    """Append one chaos record. Shadow-only: never read by the user-facing path."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def log_heartbeat(path: str, healthy: bool, detail: str = "") -> None:
    """Log the failure-recorder heartbeat.

    A `failure_path_healthy=true` line proves the recorder wrote and read back
    a synthetic failure, which makes an empty RECENT FAILURES section mean "no
    failures" rather than "recorder is broken".
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    record = {
        "kind": "failure_path_heartbeat",
        "failure_path_healthy": bool(healthy),
        "detail": detail,
        "ts": _now().isoformat(),
        "run_id": uuid.uuid4().hex,
    }
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def run_task(task_id: str, work: Callable[[], None]) -> TaskResult:
    """Execute a task with retry logic."""
    last_error: Optional[str] = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            work()
            return TaskResult(task_id=task_id, ok=True, attempts=attempt)
        except Exception as exc:  # noqa: BLE001 - failure path must be exercised
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < RETRY_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
    return TaskResult(task_id=task_id, ok=False, attempts=RETRY_ATTEMPTS, error=last_error)


def run_suite(
    tasks: Iterable[str],
    work: Callable[[str], None],
    chaos_rate: float = 0.0,
    rng: Optional[random.Random] = None,
    metrics_path: str = CHAOS_METRICS_PATH,
) -> List[TaskResult]:
    """Run tasks. With chaos_rate > 0, `chaos_rate` fraction are failed in the shadow runner."""
    rng = rng or random.Random()
    results: List[TaskResult] = []
    for task_id in tasks:
        inject = chaos_rate > 0.0 and rng.random() < chaos_rate
        if inject:
            def _work(_tid=task_id):
                raise RuntimeError(f"injected chaos failure for {_tid}")
            result = run_task(task_id, _work)
            result.injected = True
            append_chaos_metric(metrics_path, {
                "kind": "chaos_failure",
                "task_id": task_id,
                "rate": chaos_rate,
                "attempts": result.attempts,
                "error": result.error,
                "ts": _now().isoformat(),
                "run_id": uuid.uuid4().hex,
            })