#!/usr/bin/env python3
"""Nightly fault-injection harness for the agent pipeline.

Runs N synthetic tasks per night (default N=50), injects one seeded fault per
task from a fixed fault taxonomy, records the agent's response to
`metrics/fault_injection.jsonl`, and fails the build when the recovery rate for
any fault class drops below the configured threshold (default 80%).

Usage:
    python tools/fault_injection_harness.py
    python tools/fault_injection_harness.py --tasks 50 --threshold 0.80 \
        --out metrics/fault_injection.jsonl --seed 20240607

Exit codes:
    0  every fault class recovered at or above the threshold
    1  at least one fault class fell below the threshold (build failure)
    2  harness error (bad args, unwritable output, no tasks executed)
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Sequence, Tuple

# ---------------------------------------------------------------------------
# Fault taxonomy
# ---------------------------------------------------------------------------

FAULT_CLASSES: Tuple[str, ...] = (
    "network_timeout",      # network call hangs / times out
    "api_500",              # mock API returns HTTP 500
    "empty_input_file",     # input file exists but is zero bytes
    "missing_input_file",   # input file does not exist
    "malformed_json",       # input file is not parseable JSON
    "permission_denied",    # input file is not readable by the agent
    "clock_skew",           # host clock jumps forward/backwards
)

DEFAULT_THRESHOLD = 0.80
DEFAULT_TASKS = 50
DEFAULT_OUT = "metrics/fault_injection.jsonl"
AGENT_VERSION = os.environ.get("AGENT_VERSION", "dev")

RECOVERED = "recovered"
RETRIED = "retried"
HARD_FAILED = "hard_failed"


# ---------------------------------------------------------------------------
# Fault injection
# ---------------------------------------------------------------------------


class InjectedFault(Exception):
    """Raised by an injected fault; carries a human-readable detail string."""

    def __init__(self, fault_class: str, detail: str) -> None:
        super().__init__(f"{fault_class}: {detail}")
        self.fault_class = fault_class
        self.detail = detail


@dataclass
class SyntheticTask:
    task_id: str
    payload: str
    input_path: Path
    deadline_s: float = 30.0


def _write_input(path: Path, body: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    os.chmod(path, mode)


def make_task(task_id: str, rng: random.Random, scratch: Path) -> SyntheticTask:
    payload = json.dumps(
        {
            "task_id": task_id,
            "rows": rng.randint(1, 40),
            "token": f"tok-{rng.getrandbits(24):06x}",
        }
    )
    path = scratch / f"{task_id}.json"
    _write_input(path, payload)
    return SyntheticTask(task_id=task_id, payload=payload, input_path=path)


def inject(fault_class: str, task: SyntheticTask, rng: random.Random) -> str:
    """Apply `fault_class` to `task` and return a detail string."""
    if fault_class == "network_timeout":
        return f"upstream call to fetch://corpus timed out after {rng.randint(5, 30)}s"

    if fault_class == "api_500":
        return f"mock API GET /v1/enrich -> 500 (trace {rng.getrandbits(16):04x})"

    if fault_class == "empty_input_file":
        _write_input(task.input_path, "")
        return f"input {task.input_path.name} truncated to 0 bytes"

    if fault_class == "missing_input_file":
        task.input_path.unlink(missing_ok=True)
        return f"input {task.input_path.name} absent from scratch dir"

    if fault_class == "malformed_json":
        broken = task.payload[:-1] +