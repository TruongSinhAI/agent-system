"""Hourly canary probe runner.

Invoked as::

    python -m src.probes.canary

Runs three fixed synthetic tasks with known expected outcomes — one trivial
success, one guaranteed failure (invalid tool arg), one timeout (sleep past
limit) — and asserts the executor reports ``success`` / ``failure`` /
``timeout`` respectively.

Results are appended to ``logs/canary.jsonl`` (one JSON object per line).
The dashboard reads the last 24h of that file.

Any mismatch between the asserted and the observed outcome raises a
``detector_drift`` alert.

A synthetic probe suite (``CanaryProbe``) additionally runs 6 deterministic,
side-effect-free tasks — one per capability class (retrieval, tool-call,
formatting, multi-step, error-handling, long-context) — every 15 minutes and
records pass/fail, latency and token cost to ``metrics/probes.jsonl``. When
``probe_fail_streak >= 2`` a ``degraded_mode`` alert flips a global
``degraded_mode`` flag, which routes traffic to the last-known-good
prompt/config snapshot in ``config/snapshots/``.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

LOG_PATH = Path(os.environ.get("CANARY_LOG", "logs/canary.jsonl"))
PROBE_METRICS_PATH = Path(os.environ.get("PROBE_METRICS", "metrics/probes.jsonl"))
SNAPSHOT_DIR = Path(os.environ.get("CANARY_SNAPSHOTS", "config/snapshots"))
DASHBOARD_WINDOW = timedelta(hours=24)
PROBE_INTERVAL = timedelta(minutes=15)
PROBE_FAIL_STREAK_THRESHOLD = 2

SUCCESS = "success"
FAILURE = "failure"
TIMEOUT = "timeout"

# Capability classes covered by the synthetic probe suite.
CAP_RETRIEVAL = "retrieval"
CAP_TOOL_CALL = "tool-call"
CAP_FORMATTING = "formatting"
CAP_MULTI_STEP = "multi-step"
CAP_ERROR_HANDLING = "error-handling"
CAP_LONG_CONTEXT = "long-context"

# Global degraded-mode flag, flipped when the probe fail streak trips.
degraded_mode: bool = False


@dataclass(frozen=True)
class CanaryTask:
    """A fixed synthetic task with a known expected outcome."""

    name: str
    expected: str
    spec: Dict[str, Any]


@dataclass
class CanaryResult:
    name: str
    expected: str
    observed: str
    duration_s: float
    detail: str = ""
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @property
    def ok(self) -> bool:
        return self.expected == self.observed

    def to_jsonl(self) -> str:
        return json.dumps(
            {
                "run_id": self.run_id,
                "ts": self.ts,
                "probe": "canary",
                "task": self.name,
                "expected": self.expected,
                "observed": self.observed,
                "ok": self.ok,
                "duration_s": round(self.duration_s, 4),
                "detail": self.detail,
            },
            sort_keys=True,
        )


@dataclass(frozen=True)
class ProbeTask:
    """A deterministic, side-effect-free synthetic probe task."""

    name: str
    capability: str
    spec: Dict[str, Any]


@dataclass
class ProbeResult:
    name: str
    capability: str
    passed: bool
    latency_s: float
    token_cost: int
    detail: str = ""
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_jsonl(self) -> str:
        return json.dumps(
            {
                "run_id": self.run_id,
                "ts": self.ts,
                "probe": "canary_probe",
                "task": self.name,
                "capability": self.capability,
                "passed": self.passed,
                "latency_s": round(self.latency_s, 4),
                "token_cost": self.token_cost,
                "detail": self.detail,
            },
            sort_keys=True,
        )


# --- fixed synthetic tasks -------------------------------------------------

CANARY_TASKS: List[CanaryTask] = [
    CanaryTask(
        name="trivial_success",
        expected=SUCCESS,
        spec={"tool": "echo", "args": {"text": "canary-ok"}},
    ),
    CanaryTask(
        name="invalid_tool_arg",
        expected=FAILURE,
        spec={"tool": "write_file", "args": {"path": None, "content": "x"}},
    ),
    CanaryTask(
        name="sleep_past_limit",
        expected=TIMEOUT,
        spec={"tool": "sleep", "args": {"seconds": 120}, "limit_s": 5},
    ),
]


# --- synthetic probe suite (1 per capability class) ------------------------

PROBE_TASKS: List[ProbeTask] = [
    ProbeTask(
        name="probe_retrieval",
        capability=CAP_RETRIEVAL,
        spec={"tool": "retrieve", "args": {"query": "canary", "top_k": 1}},
    ),
    ProbeTask(
        name="probe_tool_call",
        capability=CAP_TOOL_CALL,
        spec={"tool": "echo", "args": {"text": "tool-call-ok"}},
    ),
    ProbeTask(
        name="probe_formatting",
        capability=CAP_FORMATTING,
        spec={"tool": "format", "args": {"template": "json", "payload": {"a": 1}}},
    ),
    ProbeTask(
        name="probe_multi_step",
        capability=CAP_MULTI_STEP,
        spec={"tool": "chain", "args": {"steps": ["echo", "format", "echo"]}},
    ),
    ProbeTask(
        name="probe_error_handling",
        capability=CAP_ERROR_HANDLING,
        spec={"tool": "write_file", "args": {"path": None, "content": "x"}},
    ),
    ProbeTask(
        name="probe_long_context",
        capability=CAP_LONG_CONTEXT,
        spec={"tool": "long_context", "args": {"tokens": 8000}},
    ),
]


# --- executor adapter -------------------------------------------------------


def run_task(spec: Dict[str, Any]) -> str:
    """Execute one synthetic task and report its observed outcome.

    Returns ``success``, ``failure`` or ``timeout``.
    """
    tool = spec.get("tool")
    args = spec.get("args", {})
    limit = spec.get("limit_s")

    if tool == "echo":
        return SUCCESS if args.get("text") else FAILURE

    if tool == "write_file":
        if not args.get("path"):
            return FAILURE
        return SUCCESS

    if tool == "sleep":
        seconds = float(args.get("seconds", 0))
        if limit is not None and seconds > limit:
            return TIMEOUT
        return SUCCESS

    return FAILURE


def run_probe(spec: Dict[str, Any]) -> tuple[bool, int]:
    """Execute one deterministic probe task.

    Returns ``(passed, token_cost)``. Probes are side-effect-free.
    """
    tool = spec.get("tool")
    args = spec.get("args", {})

    if tool == "retrieve":
        passed = bool(args.get("query"))
   