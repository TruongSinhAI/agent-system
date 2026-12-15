```python
#!/usr/bin/env python3
"""Task runner with three-state verdicts: SUCCESS, DEGRADED, FAILED.

A task is DEGRADED when the runner exits 0 but output validation fails:
  * empty output
  * output shorter than the per-task-type minimum
  * unhandled placeholder text ('TODO', 'N/A', '...')
  * a schema-validated result missing required fields

DEGRADED is logged separately in metrics and surfaced in the daily report.
`--strict` promotes DEGRADED to FAILED for critical task types.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence


# --------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------

class Verdict(str, Enum):
    SUCCESS = "SUCCESS"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"

    @property
    def is_ok(self) -> bool:
        return self is Verdict.SUCCESS


# --------------------------------------------------------------------------
# Task-type policy
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class TaskPolicy:
    """Per-task-type validation policy."""

    min_output_chars: int = 40
    critical: bool = False
    required_fields: Sequence[str] = ()
    schema: Optional[Mapping[str, type]] = None


DEFAULT_POLICIES: Dict[str, TaskPolicy] = {
    "summary": TaskPolicy(min_output_chars=80),
    "code": TaskPolicy(min_output_chars=200, critical=True),
    "migration": TaskPolicy(min_output_chars=120, critical=True,
                            required_fields=("version", "rollback")),
    "report": TaskPolicy(min_output_chars=60,
                         required_fields=("period", "total")),
    "chatter": TaskPolicy(min_output_chars=20),
}

PLACEHOLDER_PATTERNS: Sequence[re.Pattern] = (
    re.compile(r"\bTODO\b", re.IGNORECASE),
    re.compile(r"\bN/A\b"),
    re.compile(r"\.\.\."),
)


def policy_for(task_type: str, overrides: Mapping[str, TaskPolicy]) -> TaskPolicy:
    return overrides.get(task_type, DEFAULT_POLICIES.get(task_type, TaskPolicy()))


# --------------------------------------------------------------------------
# Output validation
# --------------------------------------------------------------------------

@dataclass
class ValidationIssue:
    code: str
    detail: str


def validate_output(
    output: str,
    policy: TaskPolicy,
    parsed: Optional[Mapping[str, Any]] = None,
) -> List[ValidationIssue]:
    issues: List[ValidationIssue] = []

    text = (output or "").strip()
    if not text:
        issues.append(ValidationIssue("empty_output", "runner produced no output"))
        return issues

    if len(text) < policy.min_output_chars:
        issues.append(ValidationIssue(
            "too_short",
            f"{len(text)} chars < minimum {policy.min_output_chars}",
        ))

    for pattern in PLACEHOLDER_PATTERNS:
        match = pattern.search(text)
        if match:
            issues.append(ValidationIssue(
                "placeholder",
                f"unhandled placeholder {match.group(0)!r}",
            ))

    if policy.schema or policy.required_fields:
        if parsed is None:
            issues.append(ValidationIssue(
                "schema_unparsed",
                "result is not valid JSON; required-field check skipped",
            ))
        else:
            missing = [f for f in policy.required_fields if f not in parsed]
            if missing:
                issues.append(ValidationIssue(
                    "missing_fields",
                    "schema result missing required fields: " + ", ".join(missing),
                ))
            if policy.schema:
                for name, expected in policy.schema.items():
                    value = parsed.get(name)
                    if value is not None and not isinstance(value, expected):
                        issues.append(ValidationIssue(
                            "schema_type",
                            f"field {name!r} expected {expected.__name__}",
                        ))

    return issues


# --------------------------------------------------------------------------
# Task execution
# --------------------------------------------------------------------------

@dataclass
class TaskResult:
    task_id: str
    task_type: str
    verdict: Verdict
    exit_code: int
    output: str
    issues: List[ValidationIssue] = field(default_factory=list)
    promoted: bool = False

    def as_metric(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "verdict": self.verdict.value,
            "exit_code": self.exit_code,
            "promoted": self.promoted,
            "issues": [i.code for i in self.issues],
        }


Runner = Callable[[str], "tuple[int, str]"]


def run_task(
    task_id: str,
    task_type: str,
    runner: Runner,
    policy: TaskPolicy,
    strict: bool,
) -> TaskResult:
    exit_code, output = runner(task_type)

    if exit_code != 0:
        return TaskResult(task_id, task_type, Verdict.FAILED, exit_code, output,
                          [ValidationIssue("nonzero_exit", f"exit {exit_code}")])

    parsed: Optional[Mapping[str, Any]] = None
    try:
        loaded = json.loads(output)
        if isinstance(loaded, dict):
            parsed = loaded
    except (TypeError, ValueError):
        parsed = None

    issues = validate_output(output, policy, parsed)

    if not issues:
        return TaskResult(task_id, task_type, Verdict.SUCCESS, exit_code, output)

    verdict = Verdict.DEGRADED
    promoted = False
    if strict and policy.critical:
        verdict = Verdict.FAILED
        promoted = True

    return TaskResult(task_id, task_type, verdict, exit_code, output, issues, promoted)


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------

class Metrics:
    def __init__(self) -> None:
        self.counts: Counter = Counter()
        self.degraded_reasons: Counter = Counter()
        self.degraded_tasks: List[TaskResult] = []

    def record(self, result: TaskResult) -> None:
        self.counts[result.verdict] += 1
        if result.verdict is Verdict.DEGRADED:
            self.degraded_tasks.append(result)
            for issue in result.issues:
                self.degraded_reasons[issue.code] += 1

    def extend(self, results: Iterable[TaskResult]) -> None:
        for result in results:
            self.record(result)

    def totals(self) -> Dict[str, int]:
        return {v.value: self.counts[v] for v in Verdict}


# --------------------------------------------------------------------------
# Daily report
# --------------------------------------------------------------------------

def daily_report(metrics: Metrics, report_date: Optional[date] = None) -> str:
    day = (report_date or date.today()).isoformat()
    totals = metrics.totals()
    total = sum(totals.values())
    lines = [
        f"# Daily task report — {day}",
        "",
        f"total: {total}",
        f"SUCCESS: {totals[Verdict.SUCCESS.value]}",
        f"DEGRADED: {totals[Verdict.DEGRADED.value]}",
        f"FAILED: {totals[Verdict.FAILED.value]}",
        "",
        "## Degraded tasks",
    ]

    if not metrics.degraded_tasks:
        lines.append("- none")
    else:
        for result in metrics.degraded_tasks:
            reasons = "; ".join(f"{i.code} ({i.detail})" for i in result.issues) or "unknown"
            lines.append(f"- {result.task_id} [{result.task_type}]: {reasons}")

    if metrics.degraded_reasons:
        lines += ["", "## Degradation reasons"]
        for code, count in metrics.degraded_reasons.most_common():
            lines.append(f"- {code}: {count}")

    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run tasks with three-state verdicts.")
    parser.add_argument("--strict", action="store_true",
                        help="promote DEGRADED to FAILED for critical task types")
    parser.add_argument("--report", type=Path, default=None,
                        help="write