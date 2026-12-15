"""Task execution with a post-task verification gate.

Each task may declare `success_criteria` (exit code, expected output regex,
artifact existence, or a cheap self-check prompt). After execution the gate
evaluates those criteria and writes `verified: true|false|unverified` to the
task log. `--audit` re-checks the last 100 tasks that were marked success, and
metrics report `verified_rate` separately from `success_rate`.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

VERIFIED_TRUE = "true"
VERIFIED_FALSE = "false"
VERIFIED_UNVERIFIED = "unverified"
AUDIT_WINDOW = 100


# --------------------------------------------------------------------------
# Criteria
# --------------------------------------------------------------------------


@dataclass
class SuccessCriteria:
    """Declarative acceptance criteria for a single task.

    Any subset may be set; unset fields are ignored by the gate. If no field
    is set the task is considered `unverified` rather than failed.
    """

    exit_code: Optional[int] = 0
    output_regex: Optional[str] = None
    artifacts: list[str] = field(default_factory=list)
    self_check_prompt: Optional[str] = None
    # Optional override for the cheap self-check evaluator.
    self_check: Optional[Callable[[str, "SuccessCriteria"], bool]] = None

    def is_empty(self) -> bool:
        return (
            self.exit_code is None
            and not self.output_regex
            and not self.artifacts
            and not self.self_check_prompt
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SuccessCriteria":
        return cls(
            exit_code=raw.get("exit_code", 0),
            output_regex=raw.get("output_regex"),
            artifacts=list(raw.get("artifacts") or []),
            self_check_prompt=raw.get("self_check_prompt"),
        )


# --------------------------------------------------------------------------
# Task / log records
# --------------------------------------------------------------------------


@dataclass
class Task:
    id: str
    command: str
    cwd: str = "."
    success_criteria: SuccessCriteria = field(default_factory=SuccessCriteria)
    timeout: Optional[float] = 60.0


@dataclass
class TaskLogEntry:
    id: str
    command: str
    started_at: str
    finished_at: str
    success: bool
    exit_code: Optional[int]
    verified: str  # true | false | unverified
    reasons: list[str] = field(default_factory=list)
    stdout_tail: str = ""

    def to_line(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


# --------------------------------------------------------------------------
# Gate
# --------------------------------------------------------------------------


@dataclass
class GateResult:
    verified: str
    reasons: list[str]


class VerificationGate:
    """Runs after a task finishes and classifies it as verified or not."""

    def __init__(self, root: Path = Path(".")) -> None:
        self.root = root

    def evaluate(
        self, task: Task, success: bool, exit_code: Optional[int], stdout: str
    ) -> GateResult:
        criteria = task.success_criteria
        if criteria.is_empty():
            return GateResult(VERIFIED_UNVERIFIED, ["no success_criteria declared"])

        reasons: list[str] = []

        if criteria.exit_code is not None:
            if exit_code != criteria.exit_code:
                reasons.append(
                    f"exit_code {exit_code} != expected {criteria.exit_code}"
                )

        if criteria.output_regex:
            if not re.search(criteria.output_regex, stdout, re.MULTILINE):
                reasons.append(f"output does not match /{criteria.output_regex}/")

        for artifact in criteria.artifacts:
            path = (self.root / artifact)
            if not path.exists():
                reasons.append(f"missing artifact {artifact}")

        if criteria.self_check_prompt:
            checker = criteria.self_check or default_self_check
            if not checker(criteria.self_check_prompt, criteria):
                reasons.append("self-check prompt failed")

        verified = VERIFIED_TRUE if not reasons else VERIFIED_FALSE
        return GateResult(verified, reasons)


def default_self_check(prompt: str, criteria: SuccessCriteria) -> bool:
    """Cheap self-check hook.

    Replace with a model call or heuristic. The default treats a prompt that
    still contains a failing marker as unverified.
    """
    return "FAIL" not in prompt.upper()


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------


class TaskRunner:
    def __init__(self, log_path: Path, root: Path = Path(".")) -> None:
        self.log_path = log_path
        self.root = root
        self.gate = VerificationGate(root)

    def run(self, task: Task) -> TaskLogEntry:
        started_at = _now()
        try:
            proc = subprocess.run(
                task.command,
                shell=True,
                cwd=task.cwd,
                capture_output=True,
                text=True,
                timeout=task.timeout,
            )
            exit_code: Optional[int] = proc.returncode
            stdout = proc.stdout or ""
            success = proc.returncode == 0
        except subprocess.TimeoutExpired:
            exit_code = None
            stdout = ""
            success = False

        finished_at = _now()
        gate = self.gate.evaluate(task, success, exit_code, stdout)
        entry = TaskLogEntry(
            id=task.id,
            command=task.command,
            started_at=started_at,
            finished_at=finished_at,
            success=success,
            exit_code=exit_code,
            verified=gate.verified,
            reasons=gate.reasons,
            stdout_tail=stdout[-2000:],
        )
        self.append(entry)
        return entry

    def append(self, entry: TaskLogEntry) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(entry.to_line() + "\n")

    def read_last(self, n: int = AUDIT_WINDOW) -> list[TaskLogEntry]:
        if not self.log_path.exists():
            return []
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        out: list[TaskLogEntry] = []
        for line in lines[-n:]:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            out.append(
                TaskLogEntry(
                    id=raw.get("id", ""),
                    command=raw.get("command", ""),
                    started_at=raw.get("started_at", ""),
                    finished_at=raw.get("finished_at", ""),
                    success=bool(raw.get("success")),
                    exit_code=raw.get("exit_code"),
                    verified=raw.get("verified", VERIFIED_UNVERIFIED),
                    reasons=list(raw.get("reasons") or []),
                    stdout_tail=raw.get("stdout_tail", ""),
                )
            )
        return out


# --------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------


@dataclass
class AuditReport:
    checked: int
    still_verified: int
    regressed: int
    unverified: int
    regressed_ids: list[str] = field(default_factory=list)

    @property
    def audit_pass_rate(self) -> float:
        return self.still_verified / self.checked if self.checked else 0.0


def audit(
    runner: TaskRunner, window: int = AUDIT_WINDOW, recheck: bool = True
) -> AuditReport:
    """Re-check the last `window` tasks that were marked success."""
    recent = runner.read_last(window)
    successes = [e for e in recent if e.success]
    report