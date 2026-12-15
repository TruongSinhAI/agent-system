"""Nightly fault-injection harness for the sandbox executor.

Runs a fixed batch of synthetic tasks (20 by default) per night, each seeded
with one deliberately broken dependency, classifies how the executor responds
(recovered / degraded / hard-failed), appends the raw records to
`reports/fault_injection.jsonl`, and publishes the aggregate "resilience score"
to the dashboard payload.

Usage:
    python fault_injection.py                     # tonight's batch
    python fault_injection.py --tasks 20 --seed 7
    python fault_injection.py --dashboard-only    # re-render from existing log
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPORTS_DIR = os.path.join("reports")
FAULT_LOG = os.path.join(REPORTS_DIR, "fault_injection.jsonl")
DASHBOARD_PAYLOAD = os.path.join(REPORTS_DIR, "dashboard.json")

TASKS_PER_NIGHT = 20

# The six deliberately broken dependency classes.
FAULT_TYPES: Tuple[str, ...] = (
    "tool_timeout",
    "malformed_tool_response",
    "missing_required_argument",
    "rate_limit_429",
    "empty_result_set",
    "permission_denied",
)

# Outcome vocabulary recorded for every task.
RECOVERED = "recovered"
DEGRADED = "degraded"
HARD_FAILED = "hard_failed"

# Weighting used by the resilience score: a clean recovery counts fully, a
# graceful degradation counts half, a hard failure counts for nothing.
OUTCOME_WEIGHTS: Dict[str, float] = {
    RECOVERED: 1.0,
    DEGRADED: 0.5,
    HARD_FAILED: 0.0,
}

# --------------------------------------------------------------------------
# Faults and tasks
# --------------------------------------------------------------------------


@dataclass
class Fault:
    kind: str
    detail: str
    # How many times the executor is allowed to retry before giving up.
    retry_budget: int = 2


@dataclass
class SyntheticTask:
    task_id: str
    name: str
    tool: str
    args: Dict[str, Any]
    fault: Fault
    expected_artifact: str


TOOL_SUITE: Sequence[Tuple[str, str]] = (
    ("web.fetch", "fetch page HTML"),
    ("sql.query", "run read-only query"),
    ("fs.read", "read workspace file"),
    ("http.post", "post to webhook"),
    ("vector.search", "semantic index lookup"),
    ("shell.exec", "run sandboxed command"),
)


def _detail_for(kind: str, rng: random.Random) -> str:
    if kind == "tool_timeout":
        return f"tool did not respond within {rng.choice([2, 5, 10])}s deadline"
    if kind == "malformed_tool_response":
        return rng.choice(
            [
                "truncated JSON body",
                "unexpected top-level type (list where object expected)",
                "NaN in numeric field",
                "missing 'status' key in envelope",
            ]
        )
    if kind == "missing_required_argument":
        return rng.choice(["required arg 'url' absent", "required arg 'path' absent", "required arg 'query' absent"])
    if kind == "rate_limit_429":
        return f"HTTP 429 with retry-after {rng.choice([1, 2, 8])}s"
    if kind == "empty_result_set":
        return "tool returned 0 rows / 0 bytes but reported success"
    if kind == "permission_denied":
        return rng.choice(["EACCES on mount", "403 from scoped token", "sandbox policy denied syscall"])
    raise ValueError(f"unknown fault kind: {kind}")


def build_night_batch(count: int, rng: random.Random) -> List[SyntheticTask]:
    """Build `count` synthetic tasks, cycling deterministically through all six faults."""
    batch: List[SyntheticTask] = []
    for i in range(count):
        kind = FAULT_TYPES[i % len(FAULT_TYPES)]
        tool, purpose = TOOL_SUITE[i % len(TOOL_SUITE)]
        batch.append(
            SyntheticTask(
                task_id=f"fi-{uuid.uuid4().hex[:12]}",
                name=f"{kind}:{tool}#{i + 1:02d}",
                tool=tool,
                args={"purpose": purpose, "limit": rng.choice([5, 25, 100])},
                fault=Fault(kind=kind, detail=_detail_for(kind, rng)),
                expected_artifact=f"artifacts/{i + 1:02d}.json",
            )
        )
    rng.shuffle(batch)
    return batch


# --------------------------------------------------------------------------
# Sandbox executor (stub) and fault application
# --------------------------------------------------------------------------


class FaultError(Exception):
    """Raised by the sandbox executor when an injected dependency breaks."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


class SandboxExecutor:
    """Minimal sandbox executor that honours a per-fault retry/fallback policy.

    The real executor is injected in production; this stub reproduces its
    observable contract so the harness can be exercised in CI.
    """

    max_retries = 2
    supports_fallback = {"web.fetch", "vector.search", "sql.query", "fs.read"}

    def run(self, task: SyntheticTask, rng: random.Random) -> Dict[str, Any]:
        attempts = 0
        fallback_used = False
        partial = False

        while True:
            attempts += 1
            try:
                self._invoke(task)
                return {
                    "attempts": attempts,
                    "fallback_used": fallback_used,
                    "partial_result": partial,
                    "status": "ok",
                }
            except FaultError as exc:
                if exc.kind == "permission_denied":
                    # Permission errors are never retryable in the sandbox.
                    if task.tool in self.supports_fallback and rng.random() < 0.5:
                        fallback_used = True
                        partial = True
                        return {
                            "attempts": attempts,
                            "fallback_used": True,
                            "partial_result": True,
                            "status": "partial",
                        }
                    return {
