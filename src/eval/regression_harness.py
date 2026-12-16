"""system eval — golden-trace regression harness.

Commands
--------
system eval snapshot --last N
    Sample the N most recent *successful* task traces and write them into
    tests/regression/golden/ as fixtures of the form
    (input, expected_output_shape, expected_tool_sequence).

system eval run
    Replay every golden fixture and block merge / deploy if more than 2% of
    goldens regress on output shape or tool sequence. Prints a pass/fail
    summary plus the diff of any regressed fixture.

system eval golden --pin [--last N] [--k 20]
    Build the `GoldenSet`: cluster recent task signatures by embedding and
    pin the K (default 20) most-representative signatures — one medoid per
    cluster — into eval/golden_tasks.jsonl together with their expected tool
    sequence, output schema and baseline latency.

cli eval --golden
    Replay eval/golden_tasks.jsonl on every deploy in CI. Fails the build on
    any schema break, any unexpected tool, or any >40% latency regression, and
    appends the resulting `regression_rate` to the dashboard trend line.

python -m src.eval.regression_harness --limit 50 --from-traces
    Golden-task regression harness. Samples the N (default 50) most recent
    *successful* historical tasks, re-runs each one against the current
    prompt/rules, and diffs the result against the stored reference using
    three checks:

      1. task completed (no crash, no unresolved error),
      2. tool-call sequence length matches within +/-1,
      3. semantic similarity of the output is above 0.85.

    Writes reports/regression_<date>.json and exits non-zero when the pass
    rate drops below 95%.

    --chaos
        Inject simulated failures (timeout, tool error, empty response) into
        10% of the runs to verify that the error paths still degrade cleanly
        instead of crashing. Chaos runs are scored on error-path handling,
        not on output similarity.

Wired into the pre-deploy hook (see .githooks/pre-deploy / Makefile `predeploy`).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

GOLDEN_DIR = Path("tests/regression/golden")
TRACE_STORE = Path(".system/traces")
GOLDEN_TASKS = Path("eval/golden_tasks.jsonl")
TREND_LINE = Path("eval/trends/regression_rate.jsonl")
REGRESSION_THRESHOLD = 0.02  # 2%
GOLDEN_SET_SIZE = 20  # one pinned signature per cluster
LATENCY_REGRESSION_THRESHOLD = 0.40  # 40%

# --- golden-task regression harness ---------------------------------------
REPORT_DIR = Path("reports")
DEFAULT_LIMIT = 50
PASS_RATE_THRESHOLD = 0.95  # 95%
SEMANTIC_SIMILARITY_THRESHOLD = 0.85
TOOL_SEQUENCE_TOLERANCE = 1  # +/-1 tool call
CHAOS_RATE = 0.10  # 10% of runs get a simulated failure
CHAOS_FAILURES = ("timeout", "tool_error", "empty_response")


# --------------------------------------------------------------------------
# trace sampling
# --------------------------------------------------------------------------
@dataclass
class Trace:
    trace_id: str
    input: dict[str, Any]
    output: dict[str, Any]
    tool_sequence: list[str]
    ok: bool


def load_traces(limit: int | None = None) -> list[Trace]:
    traces: list[Trace] = []
    for path in sorted(TRACE_STORE.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        raw = json.loads(path.read_text())