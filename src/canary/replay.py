```python
#!/usr/bin/env python3
"""Synthetic canary suite for `canary run [--suite core]`.

Replays a pinned set of 15-20 representative tasks on a schedule and asserts:

  1. expected tool sequence (order + cardinality),
  2. output schema validity (per-task JSON Schema),
  3. latency and token budgets.

Baselines live in ``tests/canary/baselines.json``. The run fails on any budget
breach or schema drift.

Wiring
------
* Nightly:  ``canary run --suite core`` is invoked by the scheduled job
  (see ``scripts/nightly.sh`` / CI schedule ``canary-nightly``).
* Prompt/rule change: the pre-merge hook runs the same command whenever a
  prompt template or rule file changes, so drift is caught before merge.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINES_PATH = REPO_ROOT / "tests" / "canary" / "baselines.json"
SIGNATURES_PATH = REPO_ROOT / "config" / "task_signatures.json"
TASK_TYPES_PATH = REPO_ROOT / "config" / "task_types.json"

SUITE_CORE = "core"
MIN_TASKS = 15
MAX_TASKS = 20

# Latency/token budgets are expressed as multipliers over the pinned baseline;
# a breach of any of these fails the run.
LATENCY_TOLERANCE = 1.25
TOKEN_TOLERANCE = 1.20

# Files whose change must re-trigger the canary.
WATCHED_PROMPT_GLOBS = ("prompts/**/*.md", "prompts/**/*.j2", "prompts/**/*.yaml")
WATCHED_RULE_GLOBS = ("rules/**/*.yaml", "rules/**/*.md")


@dataclass(frozen=True)
class Task:
    task_id: str
    task_type: str
    prompt: str
    expected_tools: Sequence[str]
    output_schema: Dict[str, Any]
    latency_budget_ms: int
    token_budget: int
    source: str  # "signature" | "task_type"


@dataclass
class Result:
    task_id: str
    tool_sequence: List[str]
    output: Dict[str, Any]
    latency_ms: int
    tokens: int
    schema_ok: bool
    schema_errors: List[str] = field(default_factory=list)
    sequence_ok: bool = True
    sequence_errors: List[str] = field(default_factory=list)


class CanaryFailure(Exception):
    """Raised when the canary run breaches a budget or drifts from baseline."""


# --------------------------------------------------------------------------
# Task selection
# --------------------------------------------------------------------------
def _load_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise CanaryFailure(f"missing required file: {path}")
    return json.loads(path.read_text())


def select_core_tasks() -> List[Task]:
    """Pin 15-20 tasks: top-reuse task_signatures plus one per task_type."""
    signatures = _load_json(SIGNATURES_PATH)
    task_types = _load_json(TASK_TYPES_PATH)

    ranked = sorted(
        signatures.get("task_signatures", []),
        key=lambda s: s.get("reuse_count", 0),
        reverse=True,
    )

    tasks: List[Task] = []
    seen: set[str] = set()

    for sig in ranked:
        if len(tasks) >= MIN_TASKS:
            break
        tid = sig["signature_id"]
        if tid in seen:
            continue
        seen.add(tid)
        tasks.append(_task_from_signature(sig, source="signature"))

    for tt in task_types.get("task_types", []):
        if len(tasks) >= MAX_TASKS:
            break
        tid = f"tt:{tt['task_type']}"
        if tid in seen:
            continue
        seen.add(tid)
        tasks.append(_task_from_type(tt, source="task_type"))

    if not (MIN_TASKS <= len(tasks) <= MAX_TASKS):
        raise CanaryFailure(
            f"core suite must pin {MIN_TASKS}-{MAX_TASKS} tasks, got {len(tasks)}"
        )
    return tasks


def _task_from_signature(sig: Dict[str, Any], source: str) -> Task:
    return Task(
        task_id=sig["signature_id"],
        task_type=sig["task_type"],
        prompt=sig["prompt"],
        expected_tools=tuple(sig["expected_tool_sequence"]),
        output_schema=sig["output_schema"],
        latency_budget_ms=int(sig["latency_budget_ms"] * LATENCY_TOLERANCE),
        token_budget=int(sig["token_budget"] * TOKEN_TOLERANCE),
        source=source,
    )


def _task_from_type(tt: Dict[str, Any], source: str) -> Task:
    return Task(
        task_id=f"tt:{tt['task_type']}",
        task_type=tt["task_type"],
        prompt=tt["representative_prompt"],
        expected_tools=tuple(tt["expected_tool_sequence"]),
        output_schema=tt["output_schema"],
        latency_budget_ms=int(tt["latency_budget_ms"] * LATENCY_TOLERANCE),
        token_budget=int(tt["token_budget"] * TOKEN_TOLERANCE),
        source=source,
    )


# --------------------------------------------------------------------------
# Replay + assertions
# --------------------------------------------------------------------------
def replay(task: Task) -> Result:
    start = time.perf_counter()
    trace = subprocess.run(
        [sys.executable, "-m", "agent.replay", "--task", task.task_id, "--prompt", task.prompt],
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
    )
    latency_ms = int((time.perf_counter() - start) * 1000)
    payload = json.loads(trace.stdout)

    result = Result(
        task_id=task.task_id,
        tool_sequence=list(payload["tool_sequence"]),
        output=payload["output"],
        latency_ms=latency_ms,
        tokens=int(payload["tokens"]),
        schema_ok=True,
    )

    if result.tool_sequence != list(task.expected_tools):
        result.sequence_ok = False
        result.sequence_errors.append(
            f"expected {list(task.expected_tools)}, got {result.tool_sequence}"
        )

    ok, errors = validate_schema(result.output, task.output_schema)
    result.schema_ok = ok
    result.schema_errors = errors
    return result


def validate_schema(output: Dict[str, Any], schema: Dict[str, Any]) -> tuple[bool, List[str]]:
    try:
        import jsonschema  # type: ignore
    except ImportError:
        return _fallback_validate(output, schema)
    validator = jsonschema.Draft202012Validator(schema)
    errors = [f"{'/'.join(map(str, e.path))}: {e.message}" for e in validator.iter_errors(output)]
    return (not errors, errors)


def _fallback_validate(output: Dict[str, Any], schema: Dict[str, Any]) -> tuple[bool, List[str]]:
    errors: List[str] = []
    for key in schema.get("required", []):
        if key not in output:
            errors.append(f"{key}: missing required field")
    for key, sub in schema.get("properties", {}).items():
        if key in output and "type" in sub and not isinstance(output[key], _PY_TYPES[sub["type"]]):
            errors.append(f"{key}: expected type {sub['type']}")
    return (not errors, errors)


_PY_TYPES = {
    "string": str,
    "integer": int,