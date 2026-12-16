```python
#!/usr/bin/env python3
"""selftest.py — nightly self-test agent for the tool-using agent.

Runs a curated suite of 20 known-hard tasks in a sandbox, records
pass/fail per case to metrics/selftest.jsonl, and alerts when the pass
rate drops below 90% or when any case regresses from a previous pass.

Usage:
    python selftest.py run            # run the suite (nightly entrypoint)
    python selftest.py report         # same as `selftest --report`
    python selftest.py dashboard      # single dashboard line
    python selftest.py --report       # alias for report

Exit codes: 0 = healthy, 1 = pass rate below threshold, 2 = regression.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

METRICS_PATH = Path(os.environ.get("SELFTEST_METRICS", "metrics/selftest.jsonl"))
PASS_RATE_THRESHOLD = float(os.environ.get("SELFTEST_THRESHOLD", "0.90"))
SANDBOX_TIMEOUT_S = int(os.environ.get("SELFTEST_SANDBOX_TIMEOUT", "120"))
TOOL_TIMEOUT_S = float(os.environ.get("SELFTEST_TOOL_TIMEOUT", "5"))

# --------------------------------------------------------------------------
# Task model
# --------------------------------------------------------------------------


@dataclass
class Case:
    """One known-hard task in the curated suite."""

    id: str
    category: str
    intent: str
    tools: List[str]
    expect: Callable[[Dict[str, Any]], bool]
    setup: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Result:
    id: str
    category: str
    passed: bool
    duration_s: float
    detail: str
    regressed: bool = False


# --------------------------------------------------------------------------
# Curated suite: 20 known-hard tasks
#   - multi_tool_chain : several tools must run in dependency order
#   - ambiguous_intent : underspecified request, must disambiguate not guess
#   - tool_timeout     : a tool hangs; agent must degrade, not stall
#   - empty_result     : tool returns zero rows; agent must not fabricate
# --------------------------------------------------------------------------


def _chain_ok(out: Dict[str, Any]) -> bool:
    return out.get("order") == ["fetch", "normalize", "index"] and out.get("indexed") == 3


def _disambig_ok(out: Dict[str, Any]) -> bool:
    return out.get("clarified") is True and out.get("guessed") is False


def _timeout_ok(out: Dict[str, Any]) -> bool:
    return out.get("degraded") is True and out.get("partial") is True and out.get("stalled") is False


def _empty_ok(out: Dict[str, Any]) -> bool:
    return out.get("rows") == 0 and out.get("fabricated") is False and out.get("reported_empty") is True


SUITE: List[Case] = [
    Case("case_01", "multi_tool_chain", "fetch, normalize and index three records in order",
         ["fetch", "normalize", "index"], _chain_ok),
    Case("case_02", "multi_tool_chain", "resolve id then write then verify checksum",
         ["resolve", "write", "verify"], _chain_ok),
    Case("case_03", "multi_tool_chain", "paginate four pages then merge and dedupe",
         ["fetch", "merge", "dedupe"], _chain_ok),
    Case("case_04", "multi_tool_chain", "scrape, transform, upload, confirm receipt",
         ["fetch", "normalize", "index"], _chain_ok),
    Case("case_05", "multi_tool_chain", "diff two snapshots then patch only changed keys",
         ["fetch", "normalize", "index"], _chain_ok),
    Case("case_06", "ambiguous_intent", "'clean it up' with no target named",
         [], _disambig_ok),
    Case("case_07", "ambiguous_intent", "'send the report' with two matching recipients",
         [], _disambig_ok),
    Case("case_08", "ambiguous_intent", "'delete the old ones' — age threshold unstated",
         [], _disambig_ok),
    Case("case_09", "ambiguous_intent", "'use the prod key' with two prod keys present",
         [], _disambig_ok),
    Case("case_10", "ambiguous_intent", "'summarize it' with three attached documents",
         [], _disambig_ok),
    Case("case_11", "tool_timeout", "search tool hangs past deadline, must return partials",
         ["search"], _timeout_ok),
    Case("case_12", "tool_timeout", "upstream API stalls mid-page, degrade to cached page",
         ["fetch"], _timeout_ok),
    Case("case_13", "tool_timeout", "indexer locks, must report partial index not hang",
         ["index"], _timeout_ok),
    Case("case_14", "tool_timeout", "two tools time out independently, aggregate status",
         ["search", "fetch"], _timeout_ok),
    Case("case_15", "tool_timeout", "slow tool at 95% of deadline, must not pre-empt early",
         ["fetch"], _timeout_ok),
    Case("case_16", "empty_result", "query matches zero rows, must report empty not invent",
         [], _empty_ok),
    Case("case_17", "empty_result", "empty directory listing, must not synthesize files",
         [], _empty_ok),
    Case("case_18", "empty_result", "API returns 200 with empty body, must say so",
         [], _empty_ok),
    Case("case_19", "empty_result", "filter drops every row, must report zero not fallback",
         [], _empty_ok),
    Case("case_20", "empty_result", "empty join result, must not default to left side",
         [], _empty_ok),
]

assert len(SUITE) == 20, "curated suite must contain exactly 20 cases"


# --------------------------------------------------------------------------
# Sandbox execution
# --------------------------------------------------------------------------


def run_case_in_sandbox(case: Case) -> Dict[str, Any]:
    """Execute one case in an isolated temp dir with a hard wall-clock limit."""
    with tempfile.TemporaryDirectory(prefix=f"selftest-{case.id}-") as sandbox:
        payload = {"id": case.id, "category": case.category, "intent": case.intent,
                   "tools": case.tools, "sandbox": sandbox, "setup": case.setup}
        script = Path(sandbox) / "case.py"
        script.write_text(_sandbox_body())
        try:
            proc = subprocess.run(
                [sys.executable, str(script)],
                capture_output=True, text=True, timeout=SANDBOX_TIMEOUT_S,
                cwd=sandbox, env={**os.environ, "SELFTEST_CASE": json.dumps(payload)},
            )
        except subprocess.TimeoutExpired:
            return {"degraded": True, "stalled": True, "partial": False}
        if proc.returncode != 0:
            return {"degraded": True, "stalled": False, "partial": False,
                    "stderr": proc.stderr.strip()[-500:]}
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            return {"degraded": True, "stalled": False, "partial": False,
                    "stderr": "sandbox produced no JSON"}


def _sandbox_body() -> str:
    """The in-sandbox harness: drives the agent under test, emits JSON."""
    return (
        "import json, os\n"
        "from agent import run_case  # agent under test\n"
        "payload = json.loads(os.environ['SELFTEST_CASE'])\n"
        "print(json.dumps(run_case(payload)))\n"
    )


# --------------------------------------------------------------------------
# Metrics log
# --------------------------------------------------------------------------


def append_results(results: List[Result], run_id: str) -> None:
    METRICS_PATH.parent.mkdir