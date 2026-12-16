"""Post-task verifier.

Makes the 100% success rate meaningful by checking every task artifact against
three independent gates before a task is allowed to count as a success:

  (a) schema validation against the task's declared output contract
  (b) a cheap LLM-as-judge rubric call scoring correctness / completeness /
      format on a 0-1 scale
  (c) heuristic checks: non-empty, not truncated, no TODO/placeholder text

Each task stores a `verdict` ("pass" | "fail" | "error") and a `score` (0-1).
A task is only marked success when verdict == "pass".

CLI:
    python verifier.py --replay-last N [task store path]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

DEFAULT_DB = Path(".verifier.db")

# --------------------------------------------------------------------------
# (c) heuristic checks
# --------------------------------------------------------------------------

PLACEHOLDER_PATTERNS = [
    r"\bTODO\b",
    r"\bTBD\b",
    r"\bFIXME\b",
    r"\bXXX\b",
    r"<placeholder>",
    r"\.\.\.\s*truncated",
    r"\[insert[^\]]*\]",
    r"\blorem ipsum\b",
    r"<<[^>]*>>",
]
_PLACEHOLDER_RE = re.compile("|".join(PLACEHOLDER_PATTERNS), re.IGNORECASE)
_TRUNCATION_RE = re.compile(r"(?:\.\.\.$|\[\s*cut\s*\]|\[truncated\])", re.IGNORECASE)


def heuristic_checks(artifact: Any) -> Tuple[bool, List[str]]:
    """Return (ok, failures) for the cheap non-model checks."""
    failures: List[str] = []
    if artifact is None:
        return False, ["empty"]
    if isinstance(artifact, (dict, list)) and not artifact:
        return False, ["empty"]
    text = artifact if isinstance(artifact, str) else json.dumps(artifact, default=str)
    if not text.strip():
        failures.append("empty")
    if _TRUNCATION_RE.search(text.strip()):
        failures.append("truncated")
    if _PLACEHOLDER_RE.search(text):
        failures.append("placeholder-text")
    return (not failures), failures


# --------------------------------------------------------------------------
# (a) schema validation
# --------------------------------------------------------------------------


def validate_schema(artifact: Any, contract: Optional[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """Validate an artifact against a declared output contract.

    Supported contract keys: ``type`` (object|array|string|number|integer|boolean),
    ``required`` (list of keys), ``min_length``, ``max_length``, ``pattern``.
    An absent contract is treated as "any non-null value".
    """
    if not contract:
        return (artifact is not None), []

    errors: List[str] = []
    expected = contract.get("type")
    type_map = {
        "object": dict,
        "array": list,
        "string": str,
        "number": (int, float),
        "integer": int,
        "boolean": bool,
    }
    if expected in type_map and not isinstance(artifact, type_map[expected]):
        errors.append(f"type: expected {expected}, got {type(artifact).__name__}")
        return False, errors

    if expected == "object" or isinstance(artifact, dict):
        for key in contract.get("required", []) or []:
            if key not in artifact:
                errors.append(f"missing required key: {key}")

    if isinstance(artifact, str):
        if "min_length" in contract and len(artifact) < contract["min_length"]:
            errors.append(f"too short: {len(artifact)} < {contract['min_length']}")
        if "max_length" in contract and len(artifact) > contract["max_length"]:
            errors.append(f"too long: {len(artifact)} > {contract['max_length']}")
        if "pattern" in contract and not re.search(contract["pattern"], artifact):
            errors.append(f"pattern not matched: {contract['pattern']}")

    if isinstance(artifact, list) and "min_items" in contract:
        if len(artifact) < contract["min_items"]:
            errors.append(f"too few items: {len(artifact)} < {contract['min_items']}")

    return (not errors), errors


# --------------------------------------------------------------------------
# (b) LLM-as-judge
# --------------------------------------------------------------------------

JUDGE_PROMPT = """You are a strict grader. Score the artifact for the task on three
rubrics, each 0.0-1.0:
  correctness   - does it answer the task correctly?
  completeness  - does it cover everything asked?
  format        - does it match the required output format?

Return JSON only: {"correctness":x,"completeness":y,"format":z,"reason":"..."}

TASK: {task}
CONTRACT: {contract}
ARTIFACT: {artifact}
"""


@dataclass
class JudgeResult:
    score: float
    rubric: Dict[str, float] = field(default_factory=dict)
    reason: str = ""
    error: Optional[str] = None


def default_judge(task: str, contract: Dict[str, Any], artifact: Any) -> JudgeResult:
    """Cheap rubric call. Swap the body for a small-model completion."""
    prompt = JUDGE_PROMPT.format(
        task=task,
        contract=json.dumps(contract or {}),
        artifact=artifact if isinstance(artifact, str) else json.dumps(artifact, default=str),
    )
    try:
        raw = _complete(prompt, max_tokens=200)
        data = json.loads(raw)
        rubric = {
            k: max(0.0, min(1.0, float(data.get(k, 0.0))))
            for k in ("correctness", "completeness", "format")
        }
        score = sum(rubric.values()) / 3.0
        return JudgeResult(score=score, rubric=rubric, reason=str(data.get("reason", "")))
    except Exception as exc:  # judge failure must not silently pass
        return JudgeResult(score=0.0, error=f"{type(exc).__name__}: {exc}")


def _complete(prompt: str, max_tokens: int = 200) -> str:
    """Model hook. Override with verifier.judge._complete = ..."""
    raise NotImplementedError("no judge backend configured")


# --------------------------------------------------------------------------
# verdict
# --------------------------------------------------------------------------

PASS_THRESHOLD = 0.7


@dataclass
class Verdict:
    verdict: str
    score: float
    schema_ok: bool
    heuristics_ok: bool
    failures: List[str] = field(default_factory=list)
    rubric: Dict[str, float] = field(default_factory=dict)
    reason: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "verdict": self.verdict,
            "score": self.score,
            "schema_ok": self.schema_ok,
            "heuristics_ok": self.heuristics_ok,
            "failures": self.failures,
            "rubric": self.rubric,
            "reason": self.reason,
        }


def verify(
    task: str,
    artifact: Any,
    contract: Optional[Dict[str, Any]] = None,
    judge: Callable[..., JudgeResult] = default_judge,
    threshold: float = PASS_THRESHOLD,
) -> Verdict:
    schema_ok, schema_errors = validate_schema(artifact, contract)
    heur_ok, heur_failures = heuristic_checks(artifact)
    failures = schema_errors + heur_failures

    if not schema_ok or not heur_ok:
        # cheap gates first; skip the judge call on obvious failures
        return Verdict(
            verdict="fail",
            score=0.0,
            schema_ok=schema_ok,
            heuristics_ok=heur_ok,
            failures=failures,
        )

    result = judge(task=task, contract=contract or {}, artifact=artifact)
    if result.error:
        return Verdict(
            verdict="error",
            score=0.0,
            schema_ok=True,
            heuristics_ok=True,
            failures=[