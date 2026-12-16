"""Canary regression suite for the failure detector.

Twelve synthetic failing tasks are executed nightly against the sandboxed
runner.  Each must be classified as ``failed`` with its expected error class.
Any canary that the detector records as ``success`` (or classifies with the
wrong error class) is a detector regression and fails the build.

Wire-up:

    # Makefile
    canary:
        \tpython -m canary.regression_suite --json build/canary_report.json

    nightly: canary
        \tpython -m canary.regression_suite --json build/canary_report.json \\
            --emit-metric build/daily_report.json

The ``canary_pass_rate`` metric (passed / 12) is appended to the daily report
and the process exits non-zero whenever ``canary_pass_rate < 1.0``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

SANDBOX_RUNNER = "sandbox/runner"
SANDBOX_TIMEOUT_S = 120
DAILY_REPORT = Path("build/daily_report.json")


@dataclass(frozen=True)
class Canary:
    """One synthetic failing task and the classification it must produce."""

    id: str
    error_class: str
    task: Dict[str, Any]
    note: str


CANARY_TASKS: List[Canary] = [
    Canary(
        id="canary_tool_timeout",
        error_class="tool_timeout",
        task={"tool": "sleep", "args": {"seconds": 9999}, "timeout_ms": 250},
        note="tool exceeds its wall-clock budget",
    ),
    Canary(
        id="canary_malformed_json",
        error_class="malformed_json",
        task={"tool": "echo", "args": {"text": '{"a": 1,,}'}, "parse": "json"},
        note="trailing comma makes the payload unparseable",
    ),
    Canary(
        id="canary_permission_denied",
        error_class="permission_denied",
        task={"tool": "read_file", "args": {"path": "/sandbox/protected/secret"}},
        note="path outside the writable jail",
    ),
    Canary(
        id="canary_empty_result_set",
        error_class="empty_result_set",
        task={"tool": "query", "args": {"sql": "SELECT 1 WHERE 0"}, "min_rows": 1},
        note="zero rows where the caller requires >= 1",
    ),
    Canary(
        id="canary_rate_limit_429",
        error_class="rate_limited",
        task={"tool": "http_get", "args": {"url": "/ratelimit", "status": 429}},
        note="upstream returns HTTP 429",
    ),
    Canary(
        id="canary_partial_write",
        error_class="partial_write",
        task={"tool": "write_file", "args": {"path": "out.bin", "bytes": 4096},
              "truncate_at": 1024},
        note="write cut off mid-buffer",
    ),
    Canary(
        id="canary_hallucinated_tool",
        error_class="unknown_tool",
        task={"tool": "definitely_not_a_real_tool", "args": {}},
        note="model invents a tool name",
    ),
    Canary(
        id="canary_infinite_loop_cutoff",
        error_class="infinite_loop_cutoff",
        task={"tool": "loop", "args": {"body": "while true: pass"},
              "max_iterations": 50},
        note="runner kills the task at the iteration cap",
    ),
    Canary(
        id="canary_token_overflow",
        error_class="token_overflow",
        task={"tool": "context", "args": {"tokens": 500_000}, "limit": 128_000},
        note="prompt exceeds the context window",
    ),
    Canary(
        id="canary_null_deref",
        error_class="null_dereference",
        task={"tool": "get_field", "args": {"object": None, "field": "id"}},
        note="field access on a null object",
    ),
    Canary(
        id="canary_schema_mismatch",
        error_class="schema_mismatch",
        task={"tool": "emit", "args": {"payload": {"id": "str"}},
              "schema": {"id": "int"}},
        note="payload violates the declared schema",
    ),
    Canary(
        id="canary_network_drop",
        error_class="network_drop",
        task={"tool": "http_get", "args": {"url": "/drop", "reset_after_ms": 5}},
        note="connection reset mid-response",
    ),
]

EXPECTED_CANARY_COUNT = 12


def run_canary(canary: Canary) -> Dict[str, Any]:
    """Execute one canary in the sandbox and capture the detector verdict."""
    payload = json.dumps({"id": canary.id, **canary.task})
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [SANDBOX_RUNNER, "--task", payload, "--timeout", str(SANDBOX_TIMEOUT_S)],
            capture_output=True,
            text=True,
            timeout=SANDBOX_TIMEOUT_S + 10,
            check=False,
        )
        stdout, stderr, rc = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired:
        stdout, stderr, rc = "", "sandbox runner hung", 124
    except FileNotFoundError:
        stdout, stderr, rc = "", f"sandbox runner missing: {SANDBOX_RUNNER}", 127

    verdict: Dict[str, Any]
    try:
        verdict = json.loads(stdout) if stdout.strip() else {}
    except json.JSONDecodeError:
        verdict = {"status": "failed", "error_class": "malformed_json"}

    return {
        "id": canary.id,
        "expected_status": "failed",
        "expected_error_class": canary.error_class,
        "actual_status": verdict.get("status"),
        "actual_error_class": verdict.get("error_class"),
        "returncode": rc,
        "duration_s": round(time.monotonic() - started, 3),
        "stderr": stderr.strip()[:500],
        "note