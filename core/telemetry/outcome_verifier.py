"""Independent outcome verification layer.

Runs *after* the task-success flag has been set by the executor.  Its job is
to disagree with the executor when the executor is wrong: a task can be marked
successful by the agent while producing nothing useful.  This module re-reads
the world (not the agent's claims) and applies three independent checks:

1. ``check_output_contract``  -- schema/contract validation against the task's
   declared ``expected_output`` type.
2. ``check_silent_failure``   -- heuristic that flags "success" records whose
   output is empty, truncated, or boilerplate.
3. ``check_self_consistency`` -- compares the agent's stated completion against
   a re-read of the actual side effects (files written, API calls returned 2xx).

Any disagreement is appended to ``suspect_outcomes.jsonl`` and bumps the
``verification_mismatch`` counter.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

SUSPECT_LOG_PATH = os.environ.get("SUSPECT_OUTCOMES_LOG", "suspect_outcomes.jsonl")
VERIFICATION_MISMATCH_METRIC = "verification_mismatch"
MIN_OUTPUT_LENGTH = 20
MIN_FILE_BYTES = 1
HTTP_OK_RANGE = range(200, 300)

#: Phrases that indicate the agent gave up but still reported success.
BOILERPLATE_PATTERNS: Sequence[re.Pattern] = [
    re.compile(r"\bI could not\b", re.IGNORECASE),
    re.compile(r"\bI'm (?:unable|not able) to\b", re.IGNORECASE),
    re.compile(r"\bI (?:cannot|can't) (?:complete|fulfill|do that)\b", re.IGNORECASE),
    re.compile(r"^\s*Error\s*:", re.IGNORECASE),
    re.compile(r"^\s*N/?A\.?\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:null|none|undefined|n/a|-)\s*$", re.IGNORECASE),
    re.compile(r"\b(?:TODO|TBD|FIXME|placeholder|coming soon)\b", re.IGNORECASE),
    re.compile(r"\b(?:as an AI|language model)\b", re.IGNORECASE),
]

#: Output that ends like this was cut off mid-generation.
TRUNCATION_MARKERS: Sequence[str] = ("...", "…", "[truncated", "<truncated")
_UNBALANCED = {"(": ")", "[": "]", "{": "}", '"': '"', "'": "'"}


# --------------------------------------------------------------------------
# Result types
# --------------------------------------------------------------------------


@dataclass
class CheckResult:
    """Outcome of a single verification check."""

    name: str
    passed: bool
    detail: str = ""
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class VerificationReport:
    """Aggregate result of all checks for one task record."""

    task_id: str
    agent_reported_success: bool
    checks: List[CheckResult]
    suspect: bool
    reasons: List[str]

    @property
    def failures(self) -> List[CheckResult]:
        return [c for c in self.checks if not c.passed]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent_reported_success": self.agent_reported_success,
            "suspect": self.suspect,
            "reasons": self.reasons,
            "checks": [c.to_dict() for c in self.checks],
        }


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------


class MetricsEmitter:
    """Tiny thread-safe counter registry with pluggable sinks."""

    def __init__(self, sinks: Optional[Sequence[Callable[[str, float], None]]] = None) -> None:
        self._counters: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._sinks: List[Callable[[str, float], None]] = list(sinks or [])

    def add_sink(self, sink: Callable[[str, float], None]) -> None:
        self._sinks.append(sink)

    def increment(self, name: str, value: float = 1.0) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0.0) + value
            snapshot = dict(self._counters)
        for sink in self._sinks:
            try:
                sink(name, value)
            except Exception:  # a broken sink must never break verification
                pass
        _ = snapshot

    def snapshot(self) -> Dict[str, float]:
        with self._lock:
            return dict(self._counters)


DEFAULT_METRICS = MetricsEmitter()


# --------------------------------------------------------------------------
# Check 1 -- output schema / contract validation
# --------------------------------------------------------------------------


def check_output_contract(
    task: Mapping[str, Any],
    output: Any,
    schema: Optional[Mapping[str, Any]] = None,
) -> CheckResult:
    """Validate the produced output against the task's declared contract."""

    name = "output_contract"
    expected = (task.get("expected_output") or task.get("expected_output_type") or "any")
    expected = str(expected).strip().lower()

    if expected in ("any", "none", "*", ""):
        return CheckResult(name, True, "no output contract declared", {"expected": expected})

    if schema:
        ok, detail = _validate_against_schema(output, schema)
        return CheckResult(name, ok, detail, {"expected": "schema", "detail": detail})

    validator = _CONTRACT_VALIDATORS.get(expected)
    if validator is None:
        return CheckResult(
            name,
            True,
            f"unknown expected_output type {expected!r}; contract not enforced",
            {"expected": expected, "enforced": False},
        )

    ok, detail = validator(output, task)
    return CheckResult(name, ok, detail, {"expected": expected, "enforced": True, "detail": detail})


def _validate_against_schema(value: Any, schema: Mapping[str, Any]) -> tuple[bool, str]:
    """Minimal structural check: type, required keys, and optional enum."""
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, Mapping):
            return False, f"expected object, got {type(value).__name__}"
        missing = [k for k in schema.get