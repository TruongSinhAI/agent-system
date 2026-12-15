```python
"""SilentFailureDetector — postcondition validation for task outcomes.

A 100% success rate with zero failures over 7 days is statistically
suspicious: it is more likely to indicate weak success definitions than
perfect execution. This module installs a registry of postcondition
validators that run after each task completes and reclassify the outcome
as ``suspect`` (never ``failed``) when the declared work does not appear
to have materialised.

Validators implemented:
  1. empty_or_short_output  — output is empty or under 20 chars
  2. missing_artifact       — declared output artifact absent on disk
  3. schema_mismatch        — output fails a per-task-type schema check
  4. implausibly_fast       — duration < 1% of p50 for that signature
  5. swallowed_exception    — try/except returned a default value

Suspects are appended to ``logs/suspects.jsonl`` and surfaced in the
daily digest. Replay is available via:

    sys validate --replay-suspects
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

SUSPECTS_PATH = Path("logs/suspects.jsonl")
STATS_PATH = Path("logs/signature_stats.json")
MIN_OUTPUT_CHARS = 20
DURATION_P50_RATIO = 0.01
SUSPECT_STATUS = "suspect"


# --------------------------------------------------------------------------
# Outcome model
# --------------------------------------------------------------------------

@dataclass
class TaskOutcome:
    task_id: str
    signature: str
    task_type: str
    status: str = "success"
    output: Any = None
    declared_artifacts: Sequence[str] = ()
    duration_s: float = 0.0
    swallowed_exception: Optional[str] = None
    default_returned: bool = False
    started_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    suspects: List[str] = field(default_factory=list)

    @property
    def is_suspect(self) -> bool:
        return self.status == SUSPECT_STATUS


# --------------------------------------------------------------------------
# Validator registry
# --------------------------------------------------------------------------

Validator = Callable[["TaskOutcome", "SilentFailureDetector"], Optional[str]]

VALIDATORS: Dict[str, Validator] = {}


def validator(name: str) -> Callable[[Validator], Validator]:
    def register(fn: Validator) -> Validator:
        VALIDATORS[name] = fn
        return fn

    register.__validator_name__ = name
    return register


@validator("empty_or_short_output")
def empty_or_short_output(outcome: TaskOutcome, _det: "SilentFailureDetector"):
    text = outcome.output if isinstance(outcome.output, str) else ""
    if not text.strip():
        return "output is empty"
    if len(text) < MIN_OUTPUT_CHARS:
        return f"output is {len(text)} chars (< {MIN_OUTPUT_CHARS})"
    return None


@validator("missing_artifact")
def missing_artifact(outcome: TaskOutcome, _det: "SilentFailureDetector"):
    for artifact in outcome.declared_artifacts:
        if not Path(artifact).exists():
            return f"declared artifact missing: {artifact}"
    return None


@validator("schema_mismatch")
def schema_mismatch(outcome: TaskOutcome, det: "SilentFailureDetector"):
    checker = det.schema_checkers.get(outcome.task_type)
    if checker is None:
        return None
    try:
        ok, reason = checker(outcome.output)
    except Exception as exc:  # a broken checker is itself a suspect signal
        return f"schema checker raised: {exc!r}"
    if not ok:
        return f"schema check failed for {outcome.task_type}: {reason}"
    return None


@validator("implausibly_fast")
def implausibly_fast(outcome: TaskOutcome, det: "SilentFailureDetector"):
    p50 = det.p50_for(outcome.signature)
    if p50 is None or p50 <= 0:
        return None
    if outcome.duration_s < DURATION_P50_RATIO * p50:
        return (
            f"duration {outcome.duration_s:.4f}s is "
            f"< {DURATION_P50_RATIO:.0%} of p50 {p50:.4f}s (early no-op exit?)"
        )
    return None


@validator("swallowed_exception")
def swallowed_exception(outcome: TaskOutcome, _det: "SilentFailureDetector"):
    if outcome.swallowed_exception is None:
        return None
    if outcome.default_returned:
        return (
            "exception swallowed in try/except returning default: "
            f"{outcome.swallowed_exception}"
        )
    return None


# --------------------------------------------------------------------------
# Per-task-type schema checks
# --------------------------------------------------------------------------

def _is_nonempty_mapping(value: Any) -> tuple[bool, str]:
    if not isinstance(value, Mapping):
        return False, f"expected mapping, got {type(value).__name__}"
    if not value:
        return False, "mapping is empty"
    return True, ""


def _is_nonempty_sequence(value: Any) -> tuple[bool, str]:
    if not isinstance(value, (list, tuple)):
        return False, f"expected sequence, got {type(value).__name__}"
    if not value:
        return False, "sequence is empty"
    return True, ""


DEFAULT_SCHEMA_CHECKERS: Dict[str, Callable[[Any], tuple[bool, str]]] = {
    "report": _is_nonempty_mapping,
    "extract": _is_nonempty_sequence,
    "transform": _is_nonempty_sequence,
    "notify": _is_nonempty_mapping,
}


# --------------------------------------------------------------------------
# Detector
# --------------------------------------------------------------------------

class SilentFailureDetector:
    """Runs postcondition validators after each task and reclassifies outcomes."""

    def __init__(
        self,
        suspects_path: Path = SUSPECTS_PATH,
        stats_path: Path = STATS_PATH,
        schema_checkers: Optional[Dict[str, Callable[[Any], tuple[bool, str]]]] = None,
        validators: Optional[Sequence[str]] = None,
        trace: bool = False,
    ) -> None:
        self.suspects_path = suspects_path
        self.stats_path = stats_path
        self.schema_checkers = dict(
            DEFAULT_SCHEMA_CHECKERS if schema_checkers is None else schema_checkers
        )
        self.validators = list(validators) if validators else list(VALIDATORS)
        self.trace = trace
        self._durations: Dict[str, List[float]] = {}

    # -- p50 tracking ----------------------------------------------------

    def p50_for(self, signature: str) -> Optional[float]:
        samples = self._durations.get(signature)
        if not samples:
            return None
        return statistics.median(samples)

    def _record_duration(self, outcome: TaskOutcome) -> None:
        self._durations.setdefault(outcome.signature, []).append(outcome.duration_s)

    # -- validation ------------------------------------------------------

    def validate(self, outcome: TaskOutcome) -> TaskOutcome:
        reasons: List[str] = []
        for name in self.validators:
            fn = VALIDATORS.get(name)
            if fn is None:
                continue
            try:
                reason = fn(outcome, self)
            except Exception as exc:
                reason = f"validator {name} raised: {exc!r}"
            if reason:
                reasons.append(f"{name}: {reason}")
                if self.trace:
                    print(f"[suspect] {outcome.task_id} {name}: {reason}")

        if reasons:
            outcome.status = SUSPECT_STATUS
            outcome.suspects = reasons
            self._write_suspect(outcome, reasons)

        self._record_duration(outcome)
        return outcome

    # -- persistence -----------------------------------------------------

    def _write_suspect(self, outcome: TaskOutcome, reasons: List[str]) -> None:
        self.suspects_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "task_id": outcome.task_id,
            "signature": outcome.signature,
            "task_type": outcome.task_type,
            "status": SUSPECT_STATUS,
            "duration_s": outcome.duration_s,
            "reasons": reasons,
            "output_preview": _preview(outcome.output),
        }
        with self.suspects_path.open("a", encoding="utf-8