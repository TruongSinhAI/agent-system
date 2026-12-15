```python
"""Success-assertion layer for the task runner.

Every task must declare a machine-checkable completion predicate.  After a task
run we evaluate that predicate and record a per-task verdict:

    verified    -- the predicate evaluated true
    unverified  -- the predicate could not be evaluated (missing inputs, no
                   oracle configured, timeout, ...)
    failed      -- the predicate evaluated false

Verdicts are aggregated into ``metrics/verification_coverage.json``:

    {
      "generated_at": "...",
      "total_tasks": 12,
      "verified": 9,
      "unverified": 2,
      "failed": 1,
      "verification_coverage": 0.75,
      "by_kind": {...},
      "tasks": [ {task_id, verdict, predicate_kind, reason}, ... ]
    }

``verification_coverage`` is the ratio of verified tasks to total tasks and is
surfaced in the daily report.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from glob import glob
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

METRICS_DIR = Path(os.environ.get("TASKS_METRICS_DIR", "metrics"))
VERIFICATION_COVERAGE_FILE = METRICS_DIR / "verification_coverage.json"


class Verdict(str, Enum):
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    FAILED = "failed"


class PredicateKind(str, Enum):
    EXIT_CODE = "exit_code"
    OUTPUT_SCHEMA = "output_schema"
    ARTIFACT_GLOB = "artifact_glob"
    LLM_JUDGE = "llm_judge"


# ---------------------------------------------------------------------------
# Predicate declaration
# ---------------------------------------------------------------------------


@dataclass
class CompletionPredicate:
    """A machine-checkable declaration of task completion.

    ``kind`` selects the evaluator.  The remaining fields are the kind-specific
    configuration:

    exit_code
        ``expected_exit_codes``: sequence of acceptable process exit codes
        (defaults to ``[0]``).
    output_schema
        ``schema``: a JSON-Schema-compatible dict validated against the task's
        structured output.
    artifact_glob
        ``patterns``: one or more glob patterns; ``min_matches`` (default 1)
        artifacts must exist.
    llm_judge
        ``rubric``: the rubric text handed to the judge model,
        ``judge_model``: model id, ``threshold``: minimum score in ``[0, 1]``
        (default 1.0 meaning "all criteria satisfied").
    """

    kind: PredicateKind
    expected_exit_codes: Sequence[int] = field(default_factory=lambda: [0])
    schema: Optional[Mapping[str, Any]] = None
    patterns: Sequence[str] = field(default_factory=tuple)
    min_matches: int = 1
    rubric: Optional[str] = None
    judge_model: Optional[str] = None
    threshold: float = 1.0
    # Optional escape hatch for bespoke predicates.
    evaluator: Optional[Callable[["TaskResult"], "PredicateOutcome"]] = None

    def __post_init__(self) -> None:
        self.kind = PredicateKind(self.kind)
        if self.kind is PredicateKind.OUTPUT_SCHEMA and not self.schema:
            raise ValueError("output_schema predicate requires a schema")
        if self.kind is PredicateKind.ARTIFACT_GLOB and not self.patterns:
            raise ValueError("artifact_glob predicate requires at least one pattern")
        if self.kind is PredicateKind.LLM_JUDGE and not self.rubric:
            raise ValueError("llm_judge predicate requires a rubric")
        if not 0.0 <= self.threshold <= 1.0:
            raise ValueError("threshold must be within [0, 1]")


@dataclass
class PredicateOutcome:
    """Raw result of evaluating a predicate."""

    satisfied: bool
    reason: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Task + result records
# ---------------------------------------------------------------------------


@dataclass
class Task:
    task_id: str
    predicate: CompletionPredicate
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class TaskResult:
    task_id: str
    exit_code: Optional[int] = None
    output: Any = None
    stdout: str = ""
    artifacts_root: Path = Path(".")
    judge_score: Optional[float] = None
    judge_notes: str = ""
    error: Optional[str] = None

    def matched_artifacts(self, patterns: Sequence[str]) -> List[str]:
        found: List[str] = []
        for pattern in patterns:
            for match in glob(str(self.artifacts_root / pattern), recursive=True):
                if match not in found:
                    found.append(match)
        return found


# ---------------------------------------------------------------------------
# Evaluators
# ---------------------------------------------------------------------------


def _evaluate_exit_code(result: TaskResult, predicate: CompletionPredicate) -> PredicateOutcome:
    if result.exit_code is None:
        return PredicateOutcome(False, "no exit code recorded")
    allowed = list(predicate.expected_exit_codes) or [0]
    if result.exit_code in allowed:
        return PredicateOutcome(True, f"exit code {result.exit_code} in {allowed}")
    return PredicateOutcome(
        False, f"exit code {result.exit_code} not in {allowed}", {"exit_code": result.exit_code}
    )


def _evaluate_output_schema(result: TaskResult, predicate: CompletionPredicate) -> PredicateOutcome:
    if result.output is None:
        return PredicateOutcome(False, "no structured output produced")
    errors = _schema_errors(result.output, predicate.schema or {})
    if not errors:
        return PredicateOutcome(True, "output satisfies schema")
    return PredicateOutcome(False, "; ".join(errors[:5]), {"errors": errors})


def _schema_errors(instance: Any, schema: Mapping[str, Any], path: str = "$") -> List[str]:
    """Minimal structural validator covering the subset we rely on."""
    errors: List[str] = []
    expected_type = schema.get("type")
    type_map = {
        "object": dict,
        "array": list,
        "string": str,
        "number": (int, float),
        "integer": int,
        "boolean": bool,
        "null": type(None),
    }
    if expected_type:
        py_type = type_map.get(expected_type)
        if py_type and not isinstance(instance, py_type):
            errors.append(f"{path}: expected {expected_type}, got {type(instance).__name__}")
            return errors
    if isinstance(instance, dict):
        for required in schema.get("required", []):
            if required not in instance:
                errors.append(f"{path}: missing required property '{required}'")
        properties = schema.get("properties", {})
        for key, sub_schema in properties.items():
            if key in instance:
                errors.extend(_schema_errors(instance[key], sub_schema, f"{path}.{key}"))
    if isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            errors.extend(_schema_errors(item, schema["items"], f"{path}[{index}]"))
    return errors


def _evaluate_artifact_glob(result: TaskResult, predicate: CompletionPredicate) -> PredicateOutcome:
    matches = result.matched_artifacts(predicate.patterns)
    if len(matches) >= max(1, predicate.min_matches):
        return PredicateOutcome(True, f"{len(matches)} artifact(s) matched", {"matches": matches})
    return PredicateOutcome(
        False,
        f"expected >= {predicate.min_matches} artifact(s) for {list(predicate.patterns)}, found {len(matches)}",
        {"matches": matches},
    )


def _evaluate_llm_judge(result: TaskResult, predicate: CompletionPredicate) -> PredicateOutcome:
    if result.judge_score is None:
        return PredicateOutcome(False, "no judge verdict recorded (oracle unavailable)")
    if result.judge_score >= predicate.threshold:
        return PredicateOutcome(
            True,
            f"judge score {result.judge_score} >= {predicate.threshold}",
            {"score": result.judge_score, "notes": result.j