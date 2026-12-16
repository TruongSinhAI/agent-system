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

Every non-success status is also captured as a structured record in a rolling
`failures.jsonl` (task_type, error_class, failing_tool, retry_count, trace_id,
kb_hit). `--top-errors` aggregates that rolling file; `--seed-taxonomy` writes
the error_class enum to config/error_taxonomy.yaml so the classes exist before
the first failure arrives instead of being invented post-hoc.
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
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Iterator, List, Optional

CHAOS_METRICS_PATH = os.path.join("data", "metrics", "chaos.jsonl")
HEARTBEAT_METRICS_PATH = os.path.join("data", "metrics", "heartbeat.jsonl")
FAILURES_PATH = os.path.join("data", "metrics", "failures.jsonl")
ERROR_TAXONOMY_PATH = os.path.join("config", "error_taxonomy.yaml")
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.05
RECENT_FAILURES_LIMIT = 5
FAILURE_COUNTER_WINDOW_DAYS = 7
TOP_ERRORS_WINDOW_DAYS = 7

CANARY_TASK_ID = "canary-daily"
CANARY_NAMESPACE = "canary-sandbox"
CANARY_INTERVAL_DAYS = 1
CANARY_FAILURE_WEEKDAY = 6  # Sunday: the canary fails once per week
CANARY_ALERT_THRESHOLD = 1

# Closed enum. Defined up front by --seed-taxonomy so a failure is never filed
# under a class that does not exist yet.
ERROR_CLASSES: tuple = ("timeout", "tool_error", "validation", "permission", "unknown")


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


@dataclass
class FailureRecord:
    task_type: str
    error_class: str
    failing_tool: str
    retry_count: int
    trace_id: str
    kb_hit: bool
    error: Optional[str] = None
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict:
        return {
            "task_type": self.task_type,
            "error_class": self.error_class,
            "failing_tool": self.failing_tool,
            "retry_count": self.retry_count,
            "trace_id": self.trace_id,
            "kb_hit": bool(self.kb_hit),
            "error": self.error,
            "ts": self.ts.isoformat(),
        }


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


def classify_error(error: Optional[str]) -> str:
    """Map a raw error string onto the closed error_class enum."""
    if not error:
        return "unknown"
    text = error.lower()
    if "timeout" in text or "timed out" in text or "deadline" in text:
        return "timeout"
    if "permission" in text or "