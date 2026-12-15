"""Post-task outcome verifier.

Re-checks each completed task against its own acceptance criteria and writes a
`verified` field (`true` / `false` / `unverified`) onto the task record.

Acceptance criteria checked, in order:
  1. exit code   -- the recorded process exit code equals the task's expected one
  2. output schema -- the captured stdout/stderr payload validates against the
                      task's declared `output_schema`
  3. side effects -- every path/artifact listed in `side_effects` exists on disk

CLI:
    python -m src.verifiers.outcome_verifier --backfill --days 7
    python -m src.cli verify --task <id>
    python -m src.cli verify --report
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

TASKS_PATH = Path(os.environ.get("TASKS_PATH", "data/tasks.jsonl"))
VERIFIED_TRUE = "true"
VERIFIED_FALSE = "false"
VERIFIED_UNVERIFIED = "unverified"
VALID_STATES = (VERIFIED_TRUE, VERIFIED_FALSE, VERIFIED_UNVERIFIED)

NIGHTLY_DAYS = 7
NIGHTLY_CRON = "15 2 * * *"


# --------------------------------------------------------------------------
# Criteria primitives
# --------------------------------------------------------------------------


@dataclass
class CriterionResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class VerificationReport:
    task_id: str
    verified: str = VERIFIED_UNVERIFIED
    results: List[CriterionResult] = field(default_factory=list)
    checked_at: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "verified": self.verified,
            "checked_at": self.checked_at,
            "criteria": [
                {"name": r.name, "passed": r.passed, "detail": r.detail}
                for r in self.results
            ],
        }


def check_exit_code(task: Mapping[str, Any]) -> CriterionResult:
    expected = task.get("expected_exit_code", 0)
    actual = task.get("exit_code")
    if actual is None:
        return CriterionResult("exit_code", False, "no exit code recorded")
    return CriterionResult(
        "exit_code", int(actual) == int(expected), f"expected={expected} actual={actual}"
    )


def check_output_schema(task: Mapping[str, Any]) -> CriterionResult:
    schema = task.get("output_schema")
    if not schema:
        return CriterionResult("output_schema", True, "no schema declared")
    payload = task.get("output")
    if payload is None:
        return CriterionResult("output_schema", False, "no output captured")
    try:
        errors = _validate(payload, schema)
    except Exception as exc:  # malformed schema is a verification failure
        return CriterionResult("output_schema", False, f"schema error: {exc}")
    if errors:
        return CriterionResult("output_schema", False, "; ".join(errors[:5]))
    return CriterionResult("output_schema", True, "schema satisfied")


def check_side_effects(task: Mapping[str, Any]) -> CriterionResult:
    effects: Sequence[str] = task.get("side_effects") or []
    missing = [p for p in effects if not Path(str(p)).exists()]
    if missing:
        return CriterionResult("side_effects", False, f"missing: {', '.join(missing[:5])}")
    return CriterionResult("side_effects", True, f"{len(effects)} artifact(s) present")


def _validate(payload: Any, schema: Mapping[str, Any], path: str = "$") -> List[str]:
    errors: List[str] = []
    expected_type = schema.get("type")
    if expected_type:
        py_type = {
            "object": dict,
            "array": list,
            "string": str,
            "integer": int,
            "number": (int, float),
            "boolean": bool,
            "null": type(None),
        }.get(expected_type)
        if py_type and not isinstance(payload, py_type):
            errors.append(f"{path}: expected {expected_type}")
            return errors
    if isinstance(payload, dict):
        for key in schema.get("required", []):
            if key not in payload:
                errors.append(f"{path}.{key}: required key missing")
        for key, sub in (schema.get("properties") or {}).items():
            if key in payload:
                errors.extend(_validate(payload[key], sub, f"{path}.{key}"))
    if isinstance(payload, list) and "items" in schema:
        for idx, item in enumerate(payload):
            errors.extend(_validate(item, schema["items"], f"{path}[{idx}]"))
    return errors


# --------------------------------------------------------------------------
# Verification of a single task
# --------------------------------------------------------------------------


def verify_task(task: Mapping[str, Any]) -> VerificationReport:
    report = VerificationReport(
        task_id=str(task.get("id", "")),
        checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    report.results.append(check_exit_code(task))
    report.results.append(check_output_schema(task))
    report.results.append(check_side_effects(task))
    report.verified = (
        VERIFIED_TRUE if all(r.passed for r in report.results) else VERIFIED_FALSE
    )
    return report


# --------------------------------------------------------------------------
# Task store
# --------------------------------------------------------------------------


def load_tasks(path: Path = TASKS_PATH) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    tasks: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                tasks.append(json.loads(line))
    return tasks


def save_tasks(tasks: Iterable[Mapping[str, Any]], path: Path = TASKS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for task in tasks:
            fh.write(json.dumps(task, sort_keys=False) + "\n")
    tmp.replace(path)


def is_completed(task: Mapping[str, Any]) -> bool:
    return str(task.get("status", "")).lower() in {"done", "completed", "closed"}


def backfill(days: int = NIGHTLY_DAYS, path: Path = TASKS_PATH) -> int:
    """Stamp every completed task inside the window with `unverified`."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    touched = 0
    tasks = load_tasks(path)
    for task in tasks:
        if not is_completed(task):
            continue
        raw = task.get("completed_at")
        try:
            completed = datetime.fromisoformat(str(raw)) if raw else None
        except ValueError:
            completed = None
        if completed is not None and completed.tzinfo is None:
            completed = completed.replace(tzinfo=timezone.utc)
        if completed is not None and completed < cutoff:
            continue
        if task.get("verified") not in VALID_STATES:
            task["verified"] = VERIFIED_UNVERIFIED
            touched += 1
    save_tasks(tasks, path)
    return touched


def run_verification(
    days: int = NIGHTLY_DAYS,
    task_id: Optional[str] = None,
    path: Path = TASKS_PATH,
) -> List[VerificationReport]:
    reports: List[VerificationReport] = []
    tasks = load_tasks(path)
    changed = False
    for task in tasks:
        if task_id is not None and str(task.get("id")) != task_id:
            continue
        if not is_completed(task):
            continue
        report = verify_task(task)
        if task.get("verified") != report.verified:
            changed = True
        task["verified"] = report.verified
        task["verified_at"] = report.checked_at
        reports.append(report)
    if changed:
        save_tasks(tasks, path)
    return reports


def build_report(re