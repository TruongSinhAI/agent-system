```python
#!/usr/bin/env python3
"""Task runner with an optional synthetic failure injection (chaos) mode.

Chaos mode is strictly a shadow-runner feature: injected failures are recorded
to data/metrics/chaos.jsonl and are never surfaced to end users. It exists to
verify the failure path, the retry logic, and that the RECENT FAILURES section
of the report actually populates.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, List, Optional

CHAOS_METRICS_PATH = os.path.join("data", "metrics", "chaos.jsonl")
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.05
RECENT_FAILURES_LIMIT = 5
FAILURE_COUNTER_WINDOW_DAYS = 7


@dataclass
class TaskResult:
    task_id: str
    ok: bool
    attempts: int
    error: Optional[str] = None
    injected: bool = False
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def append_chaos_metric(path: str, record: dict) -> None:
    """Append one chaos record. Shadow-only: never read by the user-facing path."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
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
        else:
            result = run_task(task_id, lambda tid=task_id: work(tid))
        results.append(result)
    return results


def recent_failures(results: Iterable[TaskResult], limit: int = RECENT_FAILURES_LIMIT) -> List[TaskResult]:
    failures = [r for r in results if not r.ok]
    failures.sort(key=lambda r: r.timestamp, reverse=True)
    return failures[:limit]


def seven_day_failure_count(results: Iterable[TaskResult], now: Optional[datetime] = None) -> int:
    cutoff = (now or _now()) - timedelta(days=FAILURE_COUNTER_WINDOW_DAYS)
    return sum(1 for r in results if not r.ok and r.timestamp >= cutoff)


def render_recent_failures_block(results: Iterable[TaskResult]) -> str:
    failures = recent_failures(results)
    if not failures:
        return ""
    lines = ["## RECENT FAILURES"]
    for r in failures:
        tag = " [chaos]" if r.injected else ""
        lines.append(f"- {r.task_id}{tag} attempts={r.attempts} {r.error}")
    lines.append(f"- 7-day failure count: {seven_day_failure_count(results)}")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chaos-rate", type=float, default=0.0,
                        help="fraction of tasks to fail in the shadow runner (e.g. 0.02)")
    parser.add_argument("--tasks", type=int, default=0)
    parser.add_argument("--metrics", default=CHAOS_METRICS_PATH)
    args = parser.parse_args(argv)

    results = run_suite(
        (f"task-{i}" for i in range(args.tasks)),
        work=lambda _tid: None,
        chaos_rate=args.chaos_rate,
        metrics_path=args.metrics,
    )
    block = render_recent_failures_block(results)
    if block:
        print(block, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```