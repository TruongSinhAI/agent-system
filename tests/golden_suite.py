"""Golden-suite regression harness for the agent tool-calling pipeline.

Run on every commit with:

    pytest tests/golden_suite.py

Each golden task records (a) the expected ``tool_sequence`` the agent must
emit, (b) a hard ``max_latency_ms`` ceiling and (c) a recorded baseline
latency used for the 1.5x drift check.  Baselines live in
``tests/golden_baselines.json``; consecutive-regression bookkeeping lives in
``tests/.golden_regression_ledger.json``.

Three invariants are asserted per task:

1. the emitted ``tool_sequence`` matches the recorded expectation exactly;
2. observed latency stays within 1.5x of the recorded baseline (and under
   the absolute ``max_latency_ms`` ceiling);
3. no golden task regresses two runs in a row.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

import pytest

TESTS_DIR = Path(__file__).resolve().parent
BASELINE_FILE = TESTS_DIR / "golden_baselines.json"
LEDGER_FILE = TESTS_DIR / ".golden_regression_ledger.json"

LATENCY_DRIFT_FACTOR = 1.5
MAX_CONSECUTIVE_REGRESSIONS = 2


# --------------------------------------------------------------------------
# Golden tasks
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GoldenTask:
    task_id: str
    task_type: str
    instruction: str
    expected_tool_sequence: Sequence[str]
    max_latency_ms: int
    baseline_latency_ms: int
    payload: Dict[str, object] = field(default_factory=dict)


GOLDEN_TASKS: List[GoldenTask] = [
    # --- retrieval -------------------------------------------------------
    GoldenTask(
        task_id="golden-retrieval-001",
        task_type="retrieval",
        instruction="Find the runbook describing the on-call rotation.",
        expected_tool_sequence=["search.index", "read.file"],
        max_latency_ms=1800,
        baseline_latency_ms=900,
    ),
    GoldenTask(
        task_id="golden-retrieval-002",
        task_type="retrieval",
        instruction="List every document mentioning 'rate limit' in docs/.",
        expected_tool_sequence=["search.index"],
        max_latency_ms=1200,
        baseline_latency_ms=650,
    ),
    GoldenTask(
        task_id="golden-retrieval-003",
        task_type="retrieval",
        instruction="Grep the repo for TODO markers and summarise them.",
        expected_tool_sequence=["search.grep", "read.file", "summarise"],
        max_latency_ms=2400,
        baseline_latency_ms=1300,
    ),
    # --- code_edit --------------------------------------------------------
    GoldenTask(
        task_id="golden-codeedit-001",
        task_type="code_edit",
        instruction="Rename the helper `fmt_ts` to `format_timestamp` in util.py.",
        expected_tool_sequence=["read.file", "search.grep", "edit.replace"],
        max_latency_ms=2600,
        baseline_latency_ms=1400,
    ),
    GoldenTask(
        task_id="golden-codeedit-002",
        task_type="code_edit",
        instruction="Add a docstring to `parse_config` in config.py.",
        expected_tool_sequence=["read.file", "edit.insert"],
        max_latency_ms=2000,
        baseline_latency_ms=1100,
    ),
    GoldenTask(
        task_id="golden-codeedit-003",
        task_type="code_edit",
        instruction="Extract the retry loop in client.py into a decorator.",
        expected_tool_sequence=[
            "read.file",
            "search.grep",
            "edit.replace",
            "run.tests",
        ],
        max_latency_ms=4200,
        baseline_latency_ms=2300,
    ),
    # --- summarisation ----------------------------------------------------
    GoldenTask(
        task_id="golden-summarise-001",
        task_type="summarisation",
        instruction="Summarise the 12-page design doc into five bullets.",
        expected_tool_sequence=["read.file", "summarise"],
        max_latency_ms=2200,
        baseline_latency_ms=1200,
    ),
    GoldenTask(
        task_id="golden-summarise-002",
        task_type="summarisation",
        instruction="Condense the last 40 commits into a release note.",
        expected_tool_sequence=["run.git", "summarise"],
        max_latency_ms=2600,
        baseline_latency_ms=1500,
    ),
    # --- planning ---------------------------------------------------------
    GoldenTask(
        task_id="golden-plan-001",
        task_type="planning",
        instruction="Plan the migration of the billing service to v2.",
        expected_tool_sequence=["search.index", "read.file", "plan.write"],
        max_latency_ms=3000,
        baseline_latency_ms=1700,
    ),
    GoldenTask(
        task_id="golden-plan-002",
        task_type="planning",
        instruction="Draft a rollout plan with rollback steps.",
        expected_tool_sequence=["plan.write"],
        max_latency_ms=1600,
        baseline_latency_ms=900,
    ),
    # --- multi-step / orchestration --------------------------------------
    GoldenTask(
        task_id="golden-multistep-001",
        task_type="multi_step",
        instruction="Locate the flaky test, fix it, and re-run the suite.",
        expected_tool_sequence=[
            "search.grep",
            "read.file",
            "run.tests",
            "edit.replace",
            "run.tests",
        ],
        max_latency_ms=6000,
        baseline_latency_ms=3200,
    ),
    GoldenTask(
        task_id="golden-multistep-002",
        task_type="multi_step",
        instruction="Bump the dependency, rebuild, and report breakage.",
        expected_tool_sequence=[
            "edit.replace",
            "run.build",
            "run.tests",
            "summarise",
        ],
        max_latency_ms=7000,
        baseline_latency_ms=3800,
    ),
    # --- tool-only / side-effecting --------------------------------------
    GoldenTask(
        task_id="golden-tool-001",
        task_type="tool_call",
        instruction="Open a ticket titled 'staging 502s' with the log excerpt.",
        expected_tool_sequence=["http.post"],
        max_latency_ms=1500,
        baseline_latency_ms=800,
    ),
    GoldenTask(
        task_id="golden-tool-002",
        task_type="tool_call",
        instruction="Query the metrics API for p99 latency over 24h.",
        expected_tool_sequence=["http.get", "summarise"],
        max_latency_ms=2100,
        baseline_latency_ms=1150,
    ),
    # --- analysis ---------------------------------------------------------
    GoldenTask(
        task_id="golden-analysis-00