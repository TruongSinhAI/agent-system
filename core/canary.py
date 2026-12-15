"""Synthetic canary suite.

Runs a fixed set of deterministic, known-answer tasks (one per supported
`task_type` in the registry) plus three deliberately-failing tasks (bad input,
missing tool, timeout) every hour via `system canary --run`, asserts the
expected outcome of every task, and appends the outcome to
`logs/canary.jsonl`.

Alerts fire when an expected-success canary fails or when an
expected-failure canary unexpectedly succeeds (or fails with the wrong error
kind).  The last-run status is exposed to the dashboard through
`dashboard_widget()`.

CLI:
    system canary --run
    system canary --last 20
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

RESULTS_PATH = Path("logs/canary.jsonl")
INTERVAL_SECONDS = 60 * 60
DEFAULT_HISTORY = 20


# --------------------------------------------------------------------------
# Task registry
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CanaryTask:
    task_id: str
    task_type: str
    payload: dict
    expected: object
    expect_failure: bool = False
    expected_error: Optional[str] = None
    timeout_ms: Optional[float] = None


def _echo(payload: dict) -> object:
    return payload["message"]


def _sum_numbers(payload: dict) -> object:
    return sum(payload["numbers"])


def _slugify(payload: dict) -> object:
    return "-".join(payload["text"].lower().split())


def _percentile(payload: dict) -> object:
    values = sorted(payload["values"])
    k = max(0, min(len(values) - 1, int(payload["index"])))
    return values[k]


def _json_roundtrip(payload: dict) -> object:
    return json.loads(json.dumps(payload["object"], sort_keys=True))


def _dedupe(payload: dict) -> object:
    seen: List[object] = []
    for item in payload["items"]:
        if item not in seen:
            seen.append(item)
    return seen


def _clamp(payload: dict) -> object