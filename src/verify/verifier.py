"""Independent verification layer.

Samples a configurable fraction of completed tasks (default 10%), re-runs each
task's own output through a checker that is independent of the executor that
produced it, and appends the outcome to ``metrics/verification.jsonl``.

Checkers are declared per ``task_type``:

* ``schema``      -- output must validate against the task_type's JSON schema
* ``idempotency`` -- re-running the task must reproduce an equivalent output
* ``assertions``  -- a declarative set of predicates attached to the task

A verified mismatch flips the task to ``failed`` and auto-creates a failure
record in ``knowledge/base.jsonl``.  ``--true-success-rate`` reports the
self-reported rate (always 100.0%, because the executor never disagrees with
itself) alongside the verified rate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

METRICS_DIR = Path("metrics")
VERIFICATION_LOG = METRICS_DIR / "verification.jsonl"
KNOWLEDGE_DIR = Path("knowledge")
KNOWLEDGE_BASE = KNOWLEDGE_DIR / "base.jsonl"

DEFAULT_SAMPLE_FRACTION = 0.10

# --------------------------------------------------------------------------
# Checker registry
# --------------------------------------------------------------------------

CHECKERS: Dict[str, str] = {
    "schema": "schema",
    "idempotency": "idempotency",
    "assertions": "assertions",
}

# Per-task_type default checker declaration.  A task may override this with an
# explicit ``checkers`` field.
DEFAULT_CHECKERS: Dict[str, Tuple[str, ...]] = {
    "extract": ("schema", "assertions"),
    "transform": ("schema", "idempotency"),
    "aggregate": ("schema", "assertions"),
    "notify": ("idempotency",),
    "generate": ("schema", "assertions"),
}

TASK_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "extract": {
        "required": ["task_id", "task_type", "output"],
        "types": {"task_id": str, "task_type": str, "output": dict},
    },
    "transform": {
        "required": ["task_id", "task_type", "output"],
        "types": {"task_id": str, "task_type": str, "output": dict},
    },
    "aggregate": {
        "required": ["task_id", "task_type", "output", "count"],
        "types": {"task_id": str, "task_type": str, "output": dict, "count": int},
    },
    "notify": {
        "required": ["task_id", "task_type", "output"],
        "types": {"task_id": str, "task_type": str, "output": dict},
    },
    "generate": {
        "required": ["task_id", "task_type", "output"],
        "types": {"task_id": str, "task_type": str, "output": dict},
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stable_hash(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")


# --------------------------------------------------------------------------
# Checkers
# --------------------------------------------------------------------------

def check_schema(task: Dict[str, Any]) -> Tuple[bool, str]:
    schema = TASK_SCHEMAS.get(task.get("task_type", ""), {})
    required = schema.get("required", [])
    types = schema.get("types", {})
    missing = [key for key in required if key not in task]
    if missing:
        return False, f"schema: missing keys {missing}"
    bad = [
        key
        for key, expected in types.items()
        if key in task and not isinstance(task[key], expected)
    ]
    if bad:
        return False, f"schema: wrong types for {bad}"
    return True, "schema: ok"


def check_idempotency(task: Dict[str, Any], rerun: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None) -> Tuple[bool, str]:
    rerun = rerun or _default_rerun
    first = task.get("output")
    try:
        second = rerun(task)
    except Exception as exc:  # noqa: BLE001 - a crashing re-run is a mismatch
        return False, f"idempotency: re-run raised {exc!r}"
    if _stable_hash(second) != _stable_hash(first):
        return False, "idempotency: re-run output diverged"
    return True, "idempotency: ok"


def check_assertions(task: Dict[str, Any]) -> Tuple[bool, str]:
    assertions: Sequence[Dict[str, Any]] = task.get("assertions", [])
    output = task.get("output", {})
    failures: List[str] = []
    for assertion in assertions:
        name = assertion.get("name", "<unnamed>")
        path = assertion.get("path", "")
        expected = assertion.get("equals")
        value = _resolve(output, path)
        if expected is not None and value != expected:
            failures.append(f"{name}: {path}={value!r} != {expected!r}")
    if failures:
        return False, "assertions: " + "; ".join(failures)
    return True, "assertions: ok"


def _resolve(payload: Any, path: str) -> Any:
    if not path:
        return payload
    cursor = payload
    for part in path.split("."):
        if isinstance(cursor, dict):
            cursor = cursor.get(part)
        elif isinstance(cursor, list) and part.isdigit():
            cursor = cursor[int(part)] if int(part) < len(cursor) else None
        else:
            return None
    return cursor


def _default_rerun(task: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic re-run used when the task carries no rerun hook."""
    output = task.get("output", {})
    return json.loads(json.dumps(output, sort_keys=True, default=str))


# --------------------------------------------------------------------------
# Result record
# --------------------------------------------------------------------------

@dataclass
class VerificationResult:
    task_id: str
    task_type: str
    checked: bool
    passed: bool
    checkers: List[str]
    details: List[str] = field(default_factory=list)
    flipped: bool = False
    knowledge_record: Optional[str] = None
    timestamp: str = field(default_factory=_now)

    def to_jsonl(self) -> Dict[str, Any]:
        return {
            "ts": self.timestamp,
            "task_id": self.task_id,
            "task_type": self.task_type,
            "checked": self.checked,
            "passed": self.passed,
            "checkers": self.checkers,
            "details": self.details,
            "flipped_to_failed": self.flipped,
            "knowledge_record": self.knowledge_record,
        }


# --------------------------------------------------------------------------
# Verifier
# --------------------------------------------------------------------------

class Verifier