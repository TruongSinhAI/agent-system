```python
"""
Synthetic canary runner.

A `canaries/` directory of small, deterministic task definitions (tool invocation,
file read/write, parse, retry-on-error, timeout path) executed on a schedule
(every 15 min by default) and after every deploy.  Each canary asserts an expected
output and records latency.  Any failure raises a `canary_breach` event carrying the
canary id, a diff of expected vs actual, and the last-known-good commit.

Wired to the CLI as:

    cli run-canaries --suite smoke|full

Layout:

    canaries/
      __init__.py          # auto-discovered canary modules (one canary per module)
      c01_tool_echo.py
      c02_tool_json.py
      ...
    .canary/
      events.jsonl         # append-only canary_breach / canary_pass events
      state.json           # last-known-good commit + rolling latency stats

If `canaries/` is absent or empty, the built-in registry below is used so the runner
is always executable (14 canaries, suites smoke|full).
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

ROOT = Path(__file__).resolve().parent
CANARY_PACKAGE = ROOT / "canaries"
EVENT_LOG = Path(os.environ.get("CANARY_EVENT_LOG", ".canary/events.jsonl"))
STATE_FILE = Path(os.environ.get("CANARY_STATE", ".canary/state.json"))
SCHEDULE_INTERVAL_S = int(os.environ.get("CANARY_INTERVAL_S", str(15 * 60)))
CANARY_TIMEOUT_S = float(os.environ.get("CANARY_TIMEOUT_S", "5.0"))
CANARY_RETRIES = int(os.environ.get("CANARY_RETRIES", "2"))

SUITES: Dict[str, Tuple[str, ...]] = {
    "smoke": ("smoke",),
    "full": ("smoke", "extended", "slow"),
}

# --------------------------------------------------------------------------- #
# event / result model
# --------------------------------------------------------------------------- #


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class CanaryResult:
    canary_id: str
    suite: str
    status: str  # pass | fail | error | timeout
    latency_ms: float
    attempts: int
    expected: Any
    actual: Any
    diff: List[str] = field(default_factory=list)
    error: Optional[str] = None
    ts: str = field(default_factory=_now)


@dataclass
class CanaryBreach:
    """Raised/emit-able event when a canary's actual output != expected output."""

    canary_id: str
    suite: str
    expected: Any
    actual: Any
    diff: List[str]
    last_known_good_commit: str
    latency_ms: float
    attempts: int
    error: Optional[str]
    ts: str = field(default_factory=_now)

    def to_event(self) -> Dict[str, Any]:
        return {
            "event": "canary_breach",
            "canary_id": self.canary_id,
            "suite": self.suite,
            "expected": self.expected,
            "actual": self.actual,
            "diff": self.diff,
            "last_known_good_commit": self.last_known_good_commit,
            "latency_ms": self.latency_ms,
            "attempts": self.attempts,
            "error": self.error,
            "ts": self.ts,
        }


# --------------------------------------------------------------------------- #
# deterministic helpers
# --------------------------------------------------------------------------- #


def run_tool(name: str, *args: str, timeout: float = CANARY_TIMEOUT_S) -> str:
    """Deterministic tool-invocation shim.

    Real deployments swap this for the agent tool dispatcher; the shim keeps
    canaries hermetic and byte-identical across runs.
    """
    if name == "echo":
        return " ".join(args)
    if name == "json":
        return json.dumps(json.loads(" ".join(args)), sort_keys=True, separators=(",", ":"))
    if name == "sha":
        import hashlib

        return hashlib.sha256(" ".join(args).encode()).hexdigest