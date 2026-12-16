```python
"""
Quality / verification layer.

Makes 'success' non-binary: every task execution is scored against a set of
hard and soft checks and the resulting score is appended to
data/metrics/quality.jsonl. A summary endpoint exposes aggregate quality.

Public surface
--------------
QualityScorer.score(task, result) -> QualityScore
    {passed, latency_ms, tokens, retries, self_check, schema_valid}

GET /metrics/summary?window=7d
    {success_rate, quality_pass_rate, avg_latency, avg_tokens, retry_rate}
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

METRICS_DIR = Path(os.environ.get("QUALITY_METRICS_DIR", "data/metrics"))
QUALITY_LOG = METRICS_DIR / "quality.jsonl"

# p95 latency baselines, in milliseconds, per task kind. A task may override
# these by declaring `latency_budget_ms` on the task itself.
P95_LATENCY_BASELINE_MS: Dict[str, float] = {
    "default": 4000.0,
    "chat": 2500.0,
    "completion": 4000.0,
    "extraction": 6000.0,
    "tool_call": 3000.0,
    "batch": 30000.0,
}

MAX_RETRIES_BEFORE_WARN = 2
MAX_RETRIES_BEFORE_FAIL = 4

# Truncation heuristics.
TRUNCATION_TAIL_PATTERNS = (
    re.compile(r"[,:;\-]\s*$"),                 # dangling connector
    re.compile(r"\w{1,3}$"),                    # dangling fragment
    re.compile(r"\{\s*\"[^\"]*\"\s*:\s*$"),     # open json object
    re.compile(r"\[\s*$"),                      # open json array
    re.compile(r"```(?:\w+)?\s*$"),             # unclosed fence
)
TRUNCATION_MARKER = re.compile(r"(\.\.\.\s*\[truncated\]|\[cut\]|<truncated>)", re.I)


# --------------------------------------------------------------------------
# Score object
# --------------------------------------------------------------------------

@dataclass
class QualityScore:
    passed: bool
    latency_ms: float
    tokens: int
    retries: int
    self_check: str          # 'pass' | 'warn' | 'fail'
    schema_valid: bool
    task_id: Optional[str] = None
    task_kind: str = "default"
    reason: str = ""
    checks: Dict[str, bool] = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------
# Schema validation (minimal, dependency-free JSON-Schema subset)
# --------------------------------------------------------------------------

def _type_ok(value: Any, expected: Optional[str]) -> bool:
    if not expected:
        return True
    return {
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "array": lambda v: isinstance(v, list),
        "object": lambda v: isinstance(v, dict),
        "null": lambda v: v is None,
    }.get(expected, lambda _: True)(value)


def validate_schema(value: Any, schema: Optional[Dict[str, Any]]) -> bool:
    """Validate `value` against a JSON-Schema-ish dict.

    Supports: type, required, properties, items, enum, minLength, maxLength,
    minimum, maximum. Unknown keywords are ignored.
    """
    if not schema:
        return True
    if schema.get("type") == "null" and value is None:
        return True
    if not _type_ok(value, schema.get("type")):
        return False

    if "enum" in schema and value not in schema["enum"]:
        return False

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            return False
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return False

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return False
        if "maximum" in schema and value > schema["maximum"]:
            return False

    if isinstance(value, dict):
        for req in schema.get("required", []):
            if req not in value:
                return False
        props = schema.get("properties", {})
        for key, sub in props.items():
            if key in value and not validate_schema(value[key], sub):
                return False

    if isinstance(value, list):
        items = schema.get("items")
        if items:
            for item in value:
                if not validate_schema(item, items):
                    return False

    return True


# --------------------------------------------------------------------------
# Truncation / emptiness detection
# --------------------------------------------------------------------------

def is_empty(result: Any) -> bool:
    if result is None:
        return True
    if isinstance(result, str):
        return result.strip() == ""
    if isinstance(result, (list, dict)):
        return len(result) == 0
    return False


def is_truncated(result: Any) -> bool:
    if not isinstance(result, str):
        return False
    text = result.rstrip()
    if TRUNCATION_MARKER.search(text):
        return True
    if len(text) >= 2 and text[-1] in ".!?\"'`)}]":
        return False
    return any(p.search(text[-40:]) for p in TRUNCATION_TAIL_PATTERNS)


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n")


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


# --------------------------------------------------------------------------
# Scorer
# --------------------------------------------------------------------------

class QualityScorer:
    """Scores a task execution against schema, completeness and latency."""

    def __init__(
        self,
        log_path: Path = QUALITY_LOG,
        baselines: Optional[Dict[str, float]] = None,
        persist: bool = True,
    ) -> None:
        self.log_path = Path(log_path)
        self.baselines = dict(P95_LATENCY_BASELINE_MS)
        if baselines:
            self.baselines.update(baselines)
        self.persist = persist

    # -- helpers ---------------------------------------------------------

    def latency_budget_ms(self, task: Dict[str, Any]) -> float:
        explicit = task.get("latency_budget_ms")
        if explicit is not None:
            return float(explicit)
        kind = task.get("kind") or task.get("type") or "default"
        return float(self.baselines.get(kind, self.baselines["default"]))

    def self_check(self, checks: Dict[str, bool], retries: int) -> str:
        if not checks["schema_valid"] or not checks["non_empty"] or not checks["not_truncated"]:
            return "fail"
        if retries >= MAX_RETRIES_BEFORE_FAIL:
            return "fail"
        if retries >= MAX_RETRIES_BEFORE_WARN or not checks["within_latency_p95"]:
            return "warn"
        return "pass"

    # -- main entry point -------------------------------------------------

    def score(self, task: Dict[str, Any], result: Any) ->