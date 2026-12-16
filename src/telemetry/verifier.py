```python
"""
verify.py — success-verification layer for the agent task runner.

A task is only counted as a "success" if an explicit assertion proves it.
Tasks whose verification could not run are reported as "unverified", never
silently folded into the success rate.

Public surface
--------------
verify(task) -> {"verdict": ..., "evidence": ...}
record_verdict(task, result) -> None
load_verdicts(path) -> list[dict]
summarize(verdicts, day) -> {"success_rate": ..., "verdict_confidence": ...}

Verdicts
--------
success      assertion passed
failure      assertion ran and failed
unverified   no assertion could be run (missing checker, crash, timeout)
error        the verifier itself raised
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

VERDICTS_PATH = Path(os.environ.get("VERDICTS_PATH", "metrics/verdicts.jsonl"))
SCHEMA_PATH = Path(os.environ.get("SCHEMA_PATH", "metrics/output_schema.json"))

PASS = "success"
FAIL = "failure"
UNVERIFIED = "unverified"
ERROR = "error"


# --------------------------------------------------------------------------
# Verdict container
# --------------------------------------------------------------------------
@dataclass
class Verdict:
    verdict: str
    evidence: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"verdict": self.verdict, "evidence": self.evidence}


# --------------------------------------------------------------------------
# Per-task-type assertions
# --------------------------------------------------------------------------
def assert_exit_code(task: dict) -> Verdict:
    """Shell/command tasks: the process must exit 0."""
    cmd = task.get("command")
    if not cmd:
        return Verdict(UNVERIFIED, {"reason": "no command recorded"})
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=task.get("timeout", 300),
        )
    except subprocess.TimeoutExpired:
        return Verdict(UNVERIFIED, {"reason": "verification timed out", "command": cmd})
    except Exception as exc:  # verifier crashed -> not a success
        return Verdict(ERROR, {"reason": f"verifier raised: {exc}", "command": cmd})

    ok = proc.returncode == 0
    return Verdict(
        PASS if ok else FAIL,
        {
            "check": "exit_code",
            "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-2000:],
            "stderr_tail": proc.stderr[-2000:],
        },
    )


def assert_output_file(task: dict) -> Verdict:
    """Artifact tasks: the expected file must exist and be non-empty."""
    path = task.get("expected_output")
    if not path:
        return Verdict(UNVERIFIED, {"reason": "no expected_output declared"})
    p = Path(path)
    if not p.exists():
        return Verdict(FAIL, {"check": "file_exists", "path": str(p)})
    size = p.stat().st_size
    if size == 0:
        return Verdict(FAIL, {"check": "file_nonempty", "path": str(p), "size": 0})
    return Verdict(PASS, {"check": "file_exists", "path": str(p), "size": size})


def assert_schema(task: dict) -> Verdict:
    """Structured-output tasks: the artifact must validate against the schema."""
    path = task.get("expected_output")
    if not path:
        return Verdict(UNVERIFIED, {"reason": "no expected_output declared"})
    try:
        import jsonschema  # optional dependency
    except ImportError:
        return Verdict(UNVERIFIED, {"reason": "jsonschema not installed"})

    try:
        payload = json.loads(Path(path).read_text())
        schema = json.loads(SCHEMA_PATH.read_text())
        jsonschema.validate(payload, schema)
    except Exception as exc:
        return Verdict(FAIL, {"check": "schema", "path": str(path), "error": str(exc)})
    return Verdict(PASS, {"check": "schema", "path": str(path), "schema": str(SCHEMA_PATH)})


def assert_llm_judge(task: dict, rubric: Optional[str] = None) -> Verdict:
    """Open-ended tasks: an LLM judge scores against an explicit rubric."""
    rubric = rubric or task.get("rubric")
    artifact = task.get("expected_output")
    if not rubric:
        return Verdict(UNVERIFIED, {"reason": "no rubric declared"})
    if not artifact or not Path(artifact).exists():
        return Verdict(FAIL, {"check": "judge_artifact_missing", "path": str(artifact)})

    prompt = (
        "Score the artifact against the rubric. Reply JSON "
        '{"score": 0-10, "passed": bool, "rationale": str}.\n\n'
        f"RUBRIC:\n{rubric}\n\nARTIFACT PATH: {artifact}\n"
    )
    try:
        raw = _judge_llm(prompt)
        parsed = json.loads(raw)
    except Exception as exc:
        return Verdict(UNVERIFIED, {"reason": f"judge unavailable: {exc}"})

    passed = bool(parsed.get("passed")) and float(parsed.get("score", 0)) >= 7
    return Verdict(
        PASS if passed else FAIL,
        {"check": "llm_judge", "score": parsed.get("score"), "rationale": parsed.get("rationale")},
    )


def _judge_llm(prompt: str) -> str:
    """Hook for the judge model. Override in tests."""
    raise NotImplementedError("no judge model configured")


CHECKERS: dict[str, Callable[[dict], Verdict]] = {
    "command": assert_exit_code,
    "artifact": assert_output_file,
    "schema": assert_schema,
    "open_ended": assert_llm_judge,
}


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
def verify(task: dict) -> dict:
    """Run the per-task-type assertion and return {verdict, evidence}."""
    kind = task.get("type")
    checker = CHECKERS.get(kind)
    if checker is None:
        return {
            "verdict": UNVERIFIED,
            "evidence": {"reason": f"no checker for task type {kind!r}"},
        }
    try:
        result = checker(task)
    except Exception as exc:
        result = Verdict(ERROR, {"reason": f"checker raised: {exc}"})
    return result.as_dict()


def record_verdict(task: dict, result: dict, path: Path = VERDICTS_PATH) -> dict:
    """Append one verdict line to metrics/verdicts.jsonl."""
    row = {
        "task_id": task.get("id"),
        "type": task.get("type"),
        "day": task.get("day") or datetime.now(timezone.utc).date().isoformat(),
        "verdict": result["verdict"],
        "evidence": result["evidence"],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(row) + "\n")
    return row


def load_verdicts(path: Path = VERDICTS_PATH) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


# --------------------------------------------------------------------------
# Daily report metrics
# --------------------------------------------------------------------------
def summarize(verdicts: list[dict], day: Optional[str] = None) -> dict:
    """success_rate over verified tasks only; verdict_confidence over all."""
    rows = [r for r in verdicts if day is None or r.get("day") == day]
    total = len(rows)
    if total == 0:
        return {"tasks": 0, "success_rate": None, "verdict_confidence": None}

    success = sum(1 for r in rows if r["verdict"] == PASS)
    verified = sum(1 for r in rows if r["verdict"] in (PASS, FAIL))
    return {
        "tasks": total,
        "success": success,