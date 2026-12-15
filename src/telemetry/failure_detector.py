```python
"""
near_miss.py -- Near-miss tracking instrumentation.

Two classes of events are tracked:

  * ``partial_success``
        The task "completed", but something degraded it:
          - it was retried before producing output
          - it produced degraded output (partial/low-quality/truncated)
          - it timed out but stayed under the hard timeout limit
          - a human had to correct it manually

  * ``silent_failure``
        The task returned success, but a downstream assertion failed
        within N subsequent steps (i.e. the failure surfaced later).

Events are appended to ``logs/telemetry.jsonl`` as newline-delimited JSON.
Each event carries a ``near_miss_reason`` field.

A daily rollup job (``run_daily_rollup``) aggregates the JSONL log and
writes ``logs/failure_rollup.csv``.

Usage
-----
    from near_miss import track_task, note_manual_correction, run_daily_rollup

    @track_task(name="summarize", timeout_s=30.0, downstream_window=5)
    def summarize(ctx):
        ...

    run_daily_rollup()          # cron: 0 0 * * *
"""

from __future__ import annotations

import csv
import datetime as _dt
import functools
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

LOG_DIR = Path(os.environ.get("NEAR_MISS_LOG_DIR", "logs"))
TELEMETRY_PATH = LOG_DIR / "telemetry.jsonl"
ROLLUP_PATH = LOG_DIR / "failure_rollup.csv"

#: How far ahead (in steps) we watch for downstream assertion failures.
DEFAULT_DOWNSTREAM_WINDOW = 5

SCHEMA_VERSION = 1

# Canonical near-miss reasons. Keep in sync with the rollup column list.
PARTIAL_SUCCESS = "partial_success"
SILENT_FAILURE = "silent_failure"

# Sub-reasons for partial_success
REASON_RETRIED = "retried"
REASON_DEGRADED_OUTPUT = "degraded_output"
REASON_SOFT_TIMEOUT = "timeout_under_limit"
REASON_MANUAL_CORRECTION = "manual_human_correction"

# Sub-reason for silent_failure
REASON_DOWNSTREAM_ASSERTION = "downstream_assertion_failed"

ALL_REASONS = (
    REASON_RETRIED,
    REASON_DEGRADED_OUTPUT,
    REASON_SOFT_TIMEOUT,
    REASON_MANUAL_CORRECTION,
    REASON_DOWNSTREAM_ASSERTION,
)

_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# Event model
# --------------------------------------------------------------------------


@dataclass
class NearMissEvent:
    """A single near-miss observation."""

    near_miss_reason: str
    kind: str  # "partial_success" | "silent_failure"
    task: str
    ts: float = field(default_factory=time.time)
    attempt: int = 1
    duration_s: Optional[float] = None
    timeout_limit_s: Optional[float] = None
    degraded: bool = False
    detail: Dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    schema_version: int = SCHEMA_VERSION

    def to_record(self) -> Dict[str, Any]:
        rec: Dict[str, Any] = {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "ts": self.ts,
            "iso_ts": _dt.datetime.fromtimestamp(self.ts, _dt.timezone.utc).isoformat(),
            "kind": self.kind,
            "near_miss_reason": self.near_miss_reason,
            "task": self.task,
            "attempt": self.attempt,
            "degraded": self.degraded,
        }
        if self.duration_s is not None:
            rec["duration_s"] = round(self.duration_s, 6)
        if self.timeout_limit_s is not None:
            rec["timeout_limit_s"] = self.timeout_limit_s
        if self.detail:
            rec["detail"] = self.detail
        return rec


# --------------------------------------------------------------------------
# Emitting telemetry
# --------------------------------------------------------------------------


def emit(event: NearMissEvent) -> NearMissEvent:
    """Append one near-miss event to ``logs/telemetry.jsonl``."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event.to_record(), ensure_ascii=False, separators=(",", ":"))
    with _LOCK:
        with TELEMETRY_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
    return event


def log_near_miss(
    kind: str,
    near_miss_reason: str,
    task: str,
    *,
    attempt: int = 1,
    duration_s: Optional[float] = None,
    timeout_limit_s: Optional[float] = None,
    degraded: bool = False,
    **detail: Any,
) -> NearMissEvent:
    """Public helper: record one near-miss event.

    ``kind`` must be ``partial_success`` or ``silent_failure``.
    ``near_miss_reason`` is the free-form/typed explanation; the canonical
    values above are recommended so the rollup can bucket them.
    """
    if kind not in (PARTIAL_SUCCESS, SILENT_FAILURE):
        raise ValueError(f"unknown near-miss kind: {kind!r}")
    return emit(
        NearMissEvent(
            kind=kind,
            near_miss_reason=near_miss_reason,
            task=task,
            attempt=attempt,
            duration_s=duration_s,
            timeout_limit_s=timeout_limit_s,
            degraded=degraded,
            detail=detail,
        )
    )


def note_manual_correction(task: str, *, detail: Optional[Dict[str, Any]] = None) -> NearMissEvent:
    """Record a human having to fix a task's output by hand."""
    return log_near_miss(
        PARTIAL_SUCCESS,
        REASON_MANUAL_CORRECTION,
        task,
        **(detail or {}),
    )


def note_downstream_failure(
    task: str,
    *,
    step: int,
    window: int,
    assertion: str,
    detail: Optional[Dict[str, Any]] = None,
) -> NearMissEvent:
    """Record a silent failure: success returned, downstream assertion broke."""
    return log_near_miss(
        SILENT_FAILURE,
        REASON_DOWNSTREAM_ASSERTION,
        task,
        step_offset=step,
        downstream_window=window,
        assertion=assertion,
        **(detail or {}),
    )


# --------------------------------------------------------------------------
# Instrumentation helpers
# --------------------------------------------------------------------------


class StepTracker:
    """Counts steps and evaluates downstream assertions for a task run.

    A task may register one or more downstream assertions. After the task
    returns "success", the tracker keeps evaluating them for up to
    ``window`` subsequent steps; the first failure is a silent failure.
    """

    def __init__(self, task: str, window: int = DEFAULT_DOWNSTREAM_WINDOW) -> None:
        self.task = task
        self.window = window
        self.step = 0
        self._assertions: List[Callable[[], bool]] = []
        self._armed = False
        self._reported = False

    def register_assertion(self, fn: Callable[[], bool], label: str = "assertion") -> None:
        self._assertions.append(fn)
        self._assertions[-1].__assert_label__ = label  # type: ignore[attr-defined]

    @contextmanager
    def armed(self) -> Iterator["StepTracker"]:
        self._armed = True
        try:
            yield self
        finally:
            self._armed = False

    def advance(self) -> bool:
        """Advance one step; return True if a downstream assertion failed."""
        self.step += 1
        if not (self._armed and not self._reported):
            return False
        if self.step > self.window:
            return False
        for fn in self._assertions:
            try:
               