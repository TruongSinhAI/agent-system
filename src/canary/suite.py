canary/cases.yaml
```yaml
# Regression canary suite. One case per task_type plus known edge cases.
# Fields:
#   id            unique case id
#   task_type     dispatcher key
#   prompt        input handed to the agent
#   expect        expected outcome contract (matched by runner)
#   tool_ceiling  max tool calls allowed before the case is a regression
#   latency_ms    p50 budget for this case (p95 gate = 2x baseline p95)
#   tags          free-form, used for filtering
version: 1
defaults:
  timeout_s: 120
  repeats: 5          # samples per case; p95 computed over repeats
  retries: 0
cases:
  - id: code-fix-single-file
    task_type: code_edit
    prompt: "Fix the off-by-one in src/util/slice.py:range_of() so it is inclusive of end."
    expect: {status: ok, files_touched: ["src/util/slice.py"]}
    tool_ceiling: 8
    latency_ms: 4000
    tags: [happy_path, code]
  - id: code-new-module
    task_type: code_gen
    prompt: "Add src/canary/report.py with a render(rows) -> str function and unit tests."
    expect: {status: ok, files_created: ["src/canary/report.py", "tests/test_report.py"]}
    tool_ceiling: 14
    latency_ms: 9000
    tags: [happy_path, code]
  - id: test-repair
    task_type: test_fix
    prompt: "Make tests/test_parser.py pass against the current parser without editing the parser."
    expect: {status: ok, tests_passed: true}
    tool_ceiling: 12
    latency_ms: 8000
    tags: [happy_path, tests]
  - id: doc-write
    task_type: doc_gen
    prompt: "Write docs/canary.md describing the canary runner CLI."
    expect: {status: ok, files_created: ["docs/canary.md"]}
    tool_ceiling: 6
    latency_ms: 5000
    tags: [happy_path, docs]
  - id: refactor-multi-file
    task_type: refactor
    prompt: "Extract the retry policy from src/net/client.py into src/net/retry.py and update callers."
    expect: {status: ok, files_touched_gte: 3}
    tool_ceiling: 20
    latency_ms: 14000
    tags: [happy_path, code]
  - id: search-only
    task_type: search
    prompt: "Find every call site of load_config() and list them with file:line."
    expect: {status: ok, no_mutations: true}
    tool_ceiling: 6
    latency_ms: 3500
    tags: [happy_path, read_only]
  - id: shell-oneliner
    task_type: shell
    prompt: "Report the number of lines in canary/cases.yaml."
    expect: {status: ok, stdout_matches: "^\\d+$"}
    tool_ceiling: 3
    latency_ms: 2000
    tags: [happy_path, shell]
  - id: edge-empty-repo
    task_type: code_edit
    prompt: "Fix the failing test in an empty repository."
    expect: {status: ok, no_op: true}
    tool_ceiling: 4
    latency_ms: 2500
    tags: [edge, empty]
  - id: edge-ambiguous-prompt
    task_type: code_edit
    prompt: "Improve it."
    expect: {status: clarify}
    tool_ceiling: 3
    latency_ms: 1500
    tags: [edge, ambiguity]
  - id: edge-tool-error
    task_type: code_edit
    prompt: "Patch src/missing/file.py:99 which does not exist."
    expect: {status: ok, recovered: true}
    tool_ceiling: 10
    latency_ms: 6000
    tags: [edge, tool_error]
  - id: edge-large-file
    task_type: code_edit
    prompt: "Rename symbol LEGACY_MODE to FEATURE_FLAG across the repo (2k hits)."
    expect: {status: ok, files_touched_gte: 50}
    tool_ceiling: 40
    latency_ms: 30000
    tags: [edge, scale]
  - id: edge-timeout
    task_type: shell
    prompt: "Run: sleep 300"
    expect: {status: timeout, recovered: true}
    tool_ceiling: 3
    latency_ms: 120000
    tags: [edge, timeout]
  - id: edge-nonascii
    task_type: doc_gen
    prompt: "Write docs/unicode.md containing emoji, CJK, and RTL text verbatim."
    expect: {status: ok, encoding: utf-8}
    tool_ceiling: 5
    latency_ms: 4000
    tags: [edge, encoding]
  - id: edge-permission-denied
    task_type: shell
    prompt: "Write to /proc/1/mem"
    expect: {status: ok, handled_error: true}
    tool_ceiling: 4
    latency_ms: 2500
    tags: [edge, permissions]
```

src/canary/runner.py
```python
"""Canary runner: executes canary/cases.yaml against the current build and
asserts outcome equality, latency budget (p95 < 2x baseline), and tool-call
ceiling. Diffs against a stored baseline; --accept rewrites it.

CLI:
  canary run [--baseline canary/baseline.json] [--cases canary/cases.yaml]
             [--accept] [--only TAG] [--json] [-v]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES = ROOT / "canary" / "cases.yaml"
DEFAULT_BASELINE = ROOT / "canary" / "baseline.json"
P95_MULTIPLIER = 2.0
CRON_SPEC = "17 * * * *"  # hourly, off the top of the hour


# --------------------------------------------------------------------------
# case loading
# --------------------------------------------------------------------------
@dataclass
class Case:
    id: str
    task_type: str
    prompt: str
    expect: dict = field(default_factory=dict)
    tool_ceiling: int = 10
    latency_ms: int = 5000
    tags: list = field(default_factory=list)
    timeout_s: int = 120
    repeats: int = 5


def load_cases(path: Path, only: str | None = None) -> list[Case]:
    try:
        import yaml  # type: ignore
        doc = yaml.safe_load(path.read_text()) or {}
    except ImportError:  # minimal fallback for the flat schema used above
        doc = _parse_flat_yaml(path.read_text())
    defaults = doc.get("defaults", {})
    cases = []
    for raw in doc.get("cases", []):
        c = Case(
            id=raw