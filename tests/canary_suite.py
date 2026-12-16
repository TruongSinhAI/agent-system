#!/usr/bin/env python3
"""
canary.py -- nightly canary / regression harness.

Wired into the test CLI as:

    tests run-canary

which dispatches to:

    python3 canary.py run-canary

The harness holds a seeded set of scenarios that are known to be hard:
malformed input, missing tool, timeout, empty result set, huge payload,
unicode / encoding edge cases, and a repeated-idempotency case. Every
scenario declares `expected_status` and `expected_tool_sequence`. Each
nightly run executes the scenarios against the CURRENT BUILD, writes
pass/fail to `metrics/canary/<date>.json`, and exits non-zero if any
scenario regresses.

Self-test suite
---------------
Alongside the nightly seeded set, `run-selftest` executes ~15
deterministic tasks that exercise the known failure paths directly
(timeout, malformed input, missing dependency, empty result set,
permission denied) and assert that the system DEGRADES GRACEFULLY rather
than crashing, hanging, or writing partial state. The suite is seeded
with the 5 most common historical failure modes even though the
last-7-days failure count is 0 -- a zero-count week is exactly when a
seed is most likely to rot unnoticed.

It runs hourly via cron (`install-cron`) and on every deploy
(`deploy-hook`), and alerts if any canary regresses.

Exit codes
----------
  0  all scenarios passed
  1  one or more scenarios regressed / failed
  2  harness error (build missing, metrics unwritable, bad scenario)
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent
METRICS_DIR = REPO_ROOT / "metrics" / "canary"
SHIM_DIR = REPO_ROOT / ".canary" / "shim"

BUILD_CMD = os.environ.get(
    "CANARY_BUILD",
    "python3 {root}/build/app.py".format(root=REPO_ROOT),
)

# Per-scenario wall clock ceiling. Anything that blows past this is a
# TIMEOUT failure, not a hang.
DEFAULT_SCENARIO_TIMEOUT = 20.0
HUGE_PAYLOAD_TIMEOUT = 90.0

# --------------------------------------------------------------------------
# self-test scheduling
# --------------------------------------------------------------------------

# Hourly. Second field is pinned so runs are deterministic in the log.
SELFTEST_CRON = "0 * * * *"
SELFTEST_LOG = METRICS_DIR / "selftest.log"
SELFTEST_STATE = METRICS_DIR / "selftest-state.json"
ALERT_WEBHOOK = os.environ.get("CANARY_ALERT_WEBHOOK", "")
ALERT_EMAIL = os.environ.get("CANARY_ALERT_EMAIL", "canary-oncall@example.com")

# The 5 most common historical failure modes. Seeded unconditionally:
# the last-7-days failure count is 0, which is precisely the condition
# under which a seed silently stops being exercised.
HISTORICAL_FAILURE_MODES: Sequence[str] = (
    "timeout",
    "malformed_input",
    "missing_tool",
    "empty_result_set",
    "permission_denied",
)


# --------------------------------------------------------------------------
# scenario model
# --------------------------------------------------------------------------

CATEGORIES = (
    "malformed_input",
    "missing_tool",
    "timeout",
    "empty_result_set",
    "huge_payload",
    "unicode_encoding",
    "idempotency",
    "permission_denied",
)


@dataclass
class Scenario:
    """One seeded, known-hard case."""

    id: str
    category: str
    summary: str
    argv: Sequence[str] = field(default_factory=list)
    stdin: Optional[str] = None
    env: Dict[str, str] = field(default_factory=dict)
    expected_status: int = 0
    expected_tool_sequence: Sequence[str] = field(default_factory=list)
    timeout: float = DEFAULT_SCENARIO_TIMEOUT
    # idempotency: how many times the identical request is replayed
    repeats: int = 1
    # idempotency: the replayed runs must produce identical status + tools
    expect_stable_across_repeats: bool = False
    # tools that must be ABSENT from PATH for this scenario
    drop_tools: Sequence[str] = field(default_factory=list)
    # tools that must be PRESENT on PATH even if the box lacks them
    require_tools: Sequence[str] = field(default_factory=list)
    tags: Sequence[str] = field(default_factory=list)


@dataclass
class SelfTest:
    """One deterministic self-test task.

    Unlike a Scenario, a SelfTest asserts a *degradation contract*: the
    build may fail, but it must fail in a declared, bounded way -- no
    traceback, no hang, no partial artifact.
    """

    id: str
    failure_mode: str
    summary: str
    argv: Sequence[str] = field(default_factory=list)
    stdin: Optional[str] = None
    env: Dict[str, str] = field(default_factory=dict)
    # statuses that count as a graceful degradation
    acceptable_status: Sequence[int] = field(default_factory=lambda: (0, 2))
    # must not appear on stderr when degrading
    forbidden_stderr: Sequence[str] = field(default_factory=tuple)
    # path that must NOT exist afterwards (no partial write)
    must_not_exist: Sequence[str] = field(default_factory=tuple)
    timeout: float = DEFAULT_SCENARIO_TIMEOUT
    deterministic: bool = True
    seed_of_historical_mode: bool = False


# --------------------------------------------------------------------------
# seeded scenarios (22)
# --------------------------------------------------------------------------

def _huge_payload(n_bytes: int = 5_000_000) -> str:
    chunk = "x" * 1000
    return (chunk * (n_bytes // len(chunk))) + "y" * (n_bytes % len(chunk))


SCENARIOS: List[Scenario] = [
    # ---------------- malformed input ----------------
    Scenario(
        id="malformed-01-truncated-json