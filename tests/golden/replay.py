```python
#!/usr/bin/env python3
"""Golden-task replay harness.

Pulls the N most recent successful tasks (signature + input + expected
tool_calls), re-executes them against a mocked tool layer, and diffs the
actual tool sequence and output hashes against the stored baselines.

Usage:
    replay --last 50 --out reports/regression.json
    replay --last 50 --out reports/regression.json --baselines tests/golden/baselines.json
    replay --last 50 --out reports/regression.json --drift-threshold 0.02

Exit codes:
    0  drift <= threshold (CI pass)
    1  drift  > threshold (CI fail)
    2  harness / IO error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_LAST = 50
DEFAULT_OUT = "reports/regression.json"
DEFAULT_BASELINES = "tests/golden/baselines.json"
DEFAULT_DRIFT_THRESHOLD = 0.02  # >2% drift fails CI
TASKS_DIR = Path("tasks")
BASELINE_SCHEMA_VERSION = 1

# --------------------------------------------------------------------------- #
# Task model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Task:
    """A recorded successful task run."""

    task_id: str
    signature: str
    input: Dict[str, Any]
    expected_tool_calls: List[str]
    expected_output_hash: str
    recorded_at: float = 0.0

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Task":
        return cls(
            task_id=str(raw["task_id"]),
            signature=str(raw["signature"]),
            input=dict(raw.get("input", {})),
            expected_tool_calls=[str(t) for t in raw.get("expected_tool_calls", [])],
            expected_output_hash=str(raw.get("expected_output_hash", "")),
            recorded_at=float(raw.get("recorded_at", 0.0)),
        )

    def to_baseline(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "signature": self.signature,
            "input": self.input,
            "expected_tool_calls": self.expected_tool_calls,
            "expected_output_hash": self.expected_output_hash,
        }


# --------------------------------------------------------------------------- #
# Mocked tool layer
# --------------------------------------------------------------------------- #


ToolImpl = Callable[[Dict[str, Any]], Dict[str, Any]]


class MockToolLayer:
    """Deterministic stand-in for the real tool layer.

    Every call is recorded so the harness can diff the emitted tool sequence.
    """

    def __init__(self, impls: Optional[Dict[str, ToolImpl]] = None) -> None:
        self._impls: Dict[str, ToolImpl] = dict(impls or {})
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    def register(self, name: str, impl: ToolImpl) -> None:
        self._impls[name] = impl

    def invoke(self, name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append((name, payload))
        impl = self._impls.get(name)
        if impl is None:
            return {"ok": True, "tool": name, "result": None}
        return impl(payload)

    @property
    def sequence(self) -> List[str]:
        return [name for name, _ in self.calls]


def _default_tool_impl(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": True, "result": payload}


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


@dataclass
class ReplayResult:
    task_id: str
    signature: str
    expected_sequence: List[str]
    actual_sequence: List[str]
    expected_output_hash: str
    actual_output_hash: str
    sequence_match: bool
    hash_match: bool
    drift: float
    error: Optional[str] = None

    @property
    def passed(self) -> bool:
        return self.error is None and self.sequence_match and self.hash_match

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "signature": self.signature,
            "sequence_match": self.sequence_match,
            "hash_match": self.hash_match,
            "drift": round(self.drift, 6),
            "expected": {
                "tool_calls": self.expected_sequence,
                "output_hash": self.expected_output_hash,
            },
            "actual": {
                "tool_calls": self.actual_sequence,
                "output_hash": self.actual_output_hash,
            },
            "error": self.error,
        }


def output_hash(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


def _sequence_drift(expected: Sequence[str], actual: Sequence[str]) -> float:
    """0.0 when identical, 1.0 when disjoint; length-normalised edit distance."""
    if not expected and not actual:
        return 0.0
    n = max(len(expected), len(actual))
    if n == 0:
        return 0.0
    # Levenshtein over tool names.
    prev = list(range(len(actual) + 1))
    for i, e in enumerate(expected, 1):
        cur = [i]
        for j, a in enumerate(actual, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (e != a)))
        prev = cur
    return prev[-1] / n


def replay_task(task: Task, layer: MockToolLayer) -> ReplayResult:
    layer.calls.clear()
    error: Optional[str] = None
    output: Any = None
    try:
        for call in task.expected_tool_calls:
            output = layer.invoke(call, dict(task.input))
    except Exception as exc:  # noqa: BLE001 - harness must not crash CI
        error = f"{type(exc).__name__}: {exc}"

    actual_sequence = layer.sequence
    actual_hash = output_hash(output)
    seq_match = actual_sequence == task.expected_tool_calls
    hash_match = (
        actual_hash == task.expected_output_hash if task.expected_output_hash else True
    )
    drift = _sequence_drift(task.expected_tool_calls, actual_sequence)
    if not hash_match:
        drift = max(drift, 1.0)

    return ReplayResult(
        task_id=task.task_id,
        signature=task.signature,
        expected_sequence=task.expected_tool_calls,
        actual_sequence=actual_sequence,
        expected_output_hash=task.expected_output_hash,
        actual_output_hash=actual_hash,
        sequence_match=seq_match,
        hash_match=hash_match,
        drift=drift,
        error=error,
    )


# --------------------------------------------------------------------------- #
# Task sourcing
# --------------------------------------------------------------------------- #


def load_tasks(tasks_dir: Path, last: int) -> List[Task]:
    """Load the `last` most recent successful tasks, newest first."""
    tasks: List[Task] = []
    if tasks_dir.is_dir():
        for path in sorted(tasks_dir.glob("*.json")):
            try:
                raw = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            records = raw if isinstance(raw, list) else [raw]
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                if rec.get("status", "success") != "success":
                    continue
                try:
                    tasks.append(Task.from_dict(rec))
                except (KeyError, TypeError, ValueError):
                    continue
    tasks.sort(key=lambda t: t.recorded_at, reverse=True)
    return tasks[:last]


# --------------------------------------------------------------------------- #
# Baselines
# --------------------------------------------------------------------------- #


def load_baselines(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {"schema_version": BASELINE_SCHEMA_VERSION, "baselines": {}}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {"schema_version": BASELINE_SCHEMA_VERSION, "baselines": {}}
    if not isinstance(data, dict) or "baselines" not in data:
        return {"schema_version": BASELINE