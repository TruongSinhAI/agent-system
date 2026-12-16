```python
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


# --------------------------------------------------------------------------
# seeded scenarios (22)
# --------------------------------------------------------------------------

def _huge_payload(n_bytes: int = 5_000_000) -> str:
    chunk = "x" * 1000
    return (chunk * (n_bytes // len(chunk))) + "y" * (n_bytes % len(chunk))


SCENARIOS: List[Scenario] = [
    # ---------------- malformed input ----------------
    Scenario(
        id="malformed-01-truncated-json",
        category="malformed_input",
        summary="stdin is a JSON document truncated mid-token",
        argv=["ingest", "--stream"],
        stdin='{"records": [{"id": 1, "name": "alpha"}, {"id": 2, "na',
        expected_status=2,
        expected_tool_sequence=["validate", "ingest"],
        tags=["json", "truncated"],
    ),
    Scenario(
        id="malformed-02-empty-stdin",
        category="malformed_input",
        summary="zero-byte stdin must not be treated as an empty batch",
        argv=["ingest", "--stream"],
        stdin="",
        expected_status=2,
        expected_tool_sequence=["validate"],
        tags=["json", "empty"],
    ),
    Scenario(
        id="malformed-03-wrong-arity",
        category="malformed_input",
        summary="flag supplied without its required value",
        argv=["ingest", "--limit"],
        stdin=None,
        expected_status=2,
        expected_tool_sequence=["validate"],
        tags=["cli", "arity"],
    ),
    Scenario(
        id="malformed-04-unknown-flag",
        category="malformed_input",
        summary="unknown flag must be rejected before any tool runs",
        argv=["ingest", "--nope", "--limit", "5"],
        stdin=None,
        expected_status=2,
        expected_tool_sequence=[],
        tags=["cli", "unknown-flag"],
    ),
    Scenario(
        id="malformed-05-nested-cycles",
        category="malformed_input",
        summary="deeply self-referential structure blows the decoder",
        argv=["ingest", "--stream"],
        stdin='{"a": {"a": {"a": {"a": ' + "[" * 400 + "]" * 400 + "}}}",
        expected_status=2,
        expected_tool_sequence=["validate"],
        tags=["json", "deep"],
    ),
    Scenario(
        id="malformed-06-nul-in-field",
        category="malformed_input",
        summary="raw NUL byte inside a string field",
        argv=["ingest", "--stream"],
        stdin='{"id": 1, "name": "a\x00b"}',
        expected_status=2,
        expected_tool_sequence=["validate", "ingest"],
        tags=["binary", "nul"],
   