```python
"""Post-execution quality validator.

Scores each completed task 0-100 across four heuristics:

  1. artifact      -- expected output artifact exists and is non-empty
  2. schema        -- output passes a type/schema check for the task's
                      declared output class
  3. completeness  -- no unexpected empty arrays / nulls where the schema
                      requires content
  4. budget        -- token count and latency within 3x of the moving
                      average for that task_signature

Tasks scoring below SUSPECT_THRESHOLD are flagged ``suspect`` and appended
to ``logs/suspect.jsonl``.  A weekly digest reports the suspect rate.

Wired into the executor as::

    if result.ok:
        verdict = quality.score(task, result)
"""

from __future__ import annotations

import json
import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

SUSPECT_THRESHOLD: float = 70.0
BUDGET_MULTIPLIER: float = 3.0
MOVING_WINDOW: int = 50
LOG_DIR = Path(os.environ.get("QUALITY_LOG_DIR", "logs"))
SUSPECT_LOG = LOG_DIR / "suspect.jsonl"
DIGEST_INTERVAL = timedelta(days=7)

WEIGHTS: Dict[str, float] = {
    "artifact": 30.0,
    "schema": 30.0,
    "completeness": 20.0,
    "budget": 20.0,
}

# --------------------------------------------------------------------------- #
# Result / task protocols
# --------------------------------------------------------------------------- #


@dataclass
class Task:
    """Minimal view of a task the validator needs."""

    task_id: str
    signature: str
    output_class: str = "json"
    expected_artifact: Optional[str] = None
    schema: Optional[Mapping[str, Any]] = None
    required_fields: Sequence[str] = ()

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Task":
        return cls(
            task_id=str(d.get("task_id", "")),
            signature=str(d.get("signature", d.get("task_id", ""))),
            output_class=str(d.get("output_class", "json")),
            expected_artifact=d.get("expected_artifact"),
            schema=d.get("schema"),
            required_fields=tuple(d.get("required_fields", ())),
        )


@dataclass
class Result:
    """Minimal view of an executor result."""

    ok: bool = True
    payload: Any = None
    artifacts: Mapping[str, Any] = field(default_factory=dict)
    tokens: int = 0
    latency_ms: float = 0.0
    error: Optional[str] = None


@dataclass
class Score:
    total: float
    parts: Dict[str, float]
    suspect: bool
    reasons: List[str]

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Schema checks
# --------------------------------------------------------------------------- #

_TYPE_MAP: Dict[str, Tuple[type, ...]] = {
    "string": (str,),
    "str": (str,),
    "integer": (int,),
    "int": (int,),
    "number": (int, float),
    "float": (float, int),
    "boolean": (bool,),
    "bool": (bool,),
    "array": (list, tuple),
    "list": (list, tuple),
    "object": (dict,),
    "dict": (dict,),
}


def _type_ok(value: Any, declared: str) -> bool:
    expected = _TYPE_MAP.get(str(declared).lower())
    if expected is None:
        return True
    if declared.lower() in ("integer", "int", "number", "float") and isinstance(value, bool):
        return False
    return isinstance(value, expected)


def check_schema(payload: Any, schema: Optional[Mapping[str, Any]]) -> Tuple[bool, List[str]]:
    """Return (ok, problems) for `payload` against a loose JSON-schema subset."""
    problems: List[str] = []
    if not schema:
        return True, problems

    expected_type = schema.get("type")
    if expected_type and not _type_ok(payload, str(expected_type)):
        problems.append(f"type: expected {expected_type}, got {type(payload).__name__}")
        return False, problems

    if isinstance(schema.get("required"), Sequence):
        if not isinstance(payload, Mapping):
            problems.append("required: payload is not an object")
        else:
            for key in schema["required"]:
                if key not in payload:
                    problems.append(f"required: missing key {key!r}")

    props: Mapping[str, Any] = schema.get("properties", {}) or {}
    if isinstance(payload, Mapping):
        for key, sub in props.items():
            if key in payload and isinstance(sub, Mapping) and sub.get("type"):
                if not _type_ok(payload[key], str(sub["type"])):
                    problems.append(f"property {key!r}: expected {sub['type']}")

    if isinstance(expected_type, str) and expected_type.lower() in ("array", "list"):
        items = schema.get("items")
        if isinstance(items, Mapping) and items.get("type"):
            for i, item in enumerate(payload or ()):  # type: ignore[union-attr]
                if not _type_ok(item, str(items["type"])):
                    problems.append(f"items[{i}]: expected {items['type']}")
                    break

    return not problems, problems


def find_unexpected_empties(payload: Any, schema: Optional[Mapping[str, Any]]) -> List[str]:
    """Flag empty arrays/nulls in positions the schema says must have content."""
    offenders: List[str] = []
    props: Mapping[str, Any] = (schema or {}).get("properties", {}) or {}
    required = set((schema or {}).get("required", ()) or ())

    def walk(value: Any, path: str) -> None:
        if isinstance(value, Mapping):
            for key, sub in value.items():
                child_path = f"{path}.{key}" if path else str(key)
                decl = props.get(key) or {}
                if sub is None and (key in required or decl.get("nullable") is False):
                    offenders.append(f"{child_path}: null where content required")
                elif isinstance(sub, (list, tuple)) and not sub and decl.get("minItems", 0):
                    offenders.append(f"{child_path}: empty array, minItems={decl['minItems']}")
                walk(sub, child_path)
        elif isinstance(value, (list, tuple)):
            for i, item in enumerate(value):
                walk(item, f"{path}[{i}]")

    walk(payload, "")
    return offenders


# --------------------------------------------------------------------------- #
# Moving averages
# --------------------------------------------------------------------------- #


class MovingAverage:
    """Fixed-window moving average per task_signature."""

    def __init__(self, window: int = MOVING_WINDOW) -> None:
        self._window = window
        self._tokens: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=window))
        self._latency: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=window))

    def record(self, signature: str, tokens: float, latency_ms: float) -> None:
        self._tokens[signature].append(float(tokens))
        self._latency[signature].append(float(latency_ms))

    def _avg(self, bucket: Dict[str, Deque[float]], signature: str) -> Optional[float]:
        data = bucket.get(signature)
        if not data:
            return None
        return sum(data) / len(data)

    def tokens_avg(self, signature: str) -> Optional[float]:
        return self._avg(self._tokens, signature)

    def latency_avg(self, signature: str) -> Optional[float]:
        return self._avg(self._latency, signature)


# --------------------------------------------------------------------------- #
# Validator
# --------------------------------------------------------------------------- #


class QualityValidator:
    def __init__(
        self,
        root: Path = Path("."),
        threshold: float = SUSPECT_THRESHOLD,
        window: int = MOVING_WINDOW,
        multiplier: float = BUDGET_MULTIPLIER,
        log_path: Path = SUSPECT_LOG,
    ) -> None:
        self.root = Path(root