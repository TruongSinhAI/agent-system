```python
"""critic_agent.py — post-execution critic for every task.

Runs after any task completes, before knowledge ingestion:

  1. LLM scoring (cheap model, fixed rubric) -> 1-5 on
     {correctness, completeness, efficiency}
  2. Deterministic check suite -> output parses, expected files exist,
     non-empty, within token budget

Gate:
  * min(dimension scores) >= 3  -> eligible for knowledge ingestion
  * any dimension score <= 2    -> open entry in knowledge/exceptions.jsonl
                                   and flag task as `soft_failure`

A rolling average of the composite score is exposed to the dashboard widget.
"""

from __future__ import annotations

import json
import re
import time
from collections import deque
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

CHEAP_MODEL = "cheap-model-v1"          # any low-cost model; scoring only
CHEAP_MODEL_MAX_TOKENS = 400
CHEAP_MODEL_TEMPERATURE = 0.0

INGESTION_THRESHOLD = 3                 # scores >= 3 are eligible
FAILURE_THRESHOLD = 2                   # scores <= 2 are soft failures

ROLLING_WINDOW = 50                     # tasks kept for the dashboard average

EXCEPTIONS_PATH = Path("knowledge/exceptions.jsonl")
SCORES_PATH = Path("knowledge/critic_scores.jsonl")

RUBRIC_VERSION = "rubric-1"

RUBRIC: Dict[str, str] = {
    "correctness": (
        "1: output is wrong, unusable, or contradicts the request. "
        "2: partially right but materially incorrect in key respects. "
        "3: substantively correct with minor errors. "
        "4: correct and well-reasoned, trivial nits only. "
        "5: fully correct, verified, no defects."
    ),
    "completeness": (
        "1: ignores most of the request. "
        "2: addresses some requirements, leaves important ones undone. "
        "3: addresses all explicit requirements, minor gaps. "
        "4: addresses everything including reasonable implied needs. "
        "5: exhaustive; nothing left for the requester to ask for."
    ),
    "efficiency": (
        "1: wasteful, runaway, or far over budget. "
        "2: works but noticeably wasteful or convoluted. "
        "3: reasonable cost for the result. "
        "4: lean and direct. "
        "5: minimal steps and tokens with no loss of quality."
    ),
}

DIMENSIONS: Sequence[str] = ("correctness", "completeness", "efficiency")

SCHEMA_INSTRUCTION = (
    "Respond with JSON only, no prose, matching:\n"
    '{"correctness": <int 1-5>, "completeness": <int 1-5>, '
    '"efficiency": <int 1-5>, "notes": "<= 400 chars"}'
)

# --------------------------------------------------------------------------
# Deterministic checks
# --------------------------------------------------------------------------


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DeterministicReport:
    checks: List[CheckResult] = field(default_factory=list)

    @property
    def all_passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def score(self) -> int:
        """Deterministic 1-5 score derived from check pass rate."""
        if not self.checks:
            return 3
        passed = sum(1 for c in self.checks if c.passed)
        ratio = passed / len(self.checks)
        if ratio == 1.0:
            return 5
        if ratio >= 0.75:
            return 4
        if ratio >= 0.5:
            return 3
        if ratio >= 0.25:
            return 2
        return 1

    def as_dict(self) -> Dict[str, Any]:
        return {
            "all_passed": self.all_passed,
            "score": self.score,
            "checks": [c.as_dict() for c in self.checks],
        }


def check_parses(output: str, parser: Optional[Callable[[str], Any]] = None) -> CheckResult:
    """Output parses under the task's declared parser (or as JSON/text)."""
    if not isinstance(output, str):
        return CheckResult("parses", False, f"output is {type(output).__name__}, expected str")
    if parser is None:
        try:
            json.loads(output)
        except Exception as exc:  # noqa: BLE001
            return CheckResult("parses", False, f"not valid JSON: {exc}")
        return CheckResult("parses", True, "valid JSON")
    try:
        parser(output)
    except Exception as exc:  # noqa: BLE001
        return CheckResult("parses", False, f"parser raised: {exc}")
    return CheckResult("parses", True, "parser accepted output")


def check_expected_files(paths: Iterable[Path]) -> CheckResult:
    missing = [str(p) for p in paths if not Path(p).exists()]
    if missing:
        return CheckResult("expected_files", False, f"missing: {missing}")
    return CheckResult("expected_files", True, "all expected files present")


def check_non_empty(output: str, paths: Iterable[Path] = ()) -> CheckResult:
    if not output.strip():
        return CheckResult("non_empty", False, "output is empty")
    empty = [str(p) for p in paths if Path(p).exists() and Path(p).stat().st_size == 0]
    if empty:
        return CheckResult("non_empty", False, f"zero-byte files: {empty}")
    return CheckResult("non_empty", True, "output and artifacts non-empty")


def check_token_budget(usage_tokens: int, budget_tokens: int) -> CheckResult:
    if budget_tokens <= 0:
        return CheckResult("token_budget", True, "no budget declared")
    if usage_tokens > budget_tokens:
        return CheckResult(
            "token_budget",
            False,
            f"used {usage_tokens} > budget {budget_tokens} "
            f"({usage_tokens / budget_tokens:.0%})",
        )
    return CheckResult("token_budget", True, f"used {usage_tokens} of {budget_tokens}")


def run_deterministic_suite(
    task: Dict[str, Any],
    output: str,
    parser: Optional[Callable[[str], Any]] = None,
) -> DeterministicReport:
    report = DeterministicReport()
    expected = [Path(p) for p in task.get("expected_files", [])]
    report.checks.append(check_parses(output, parser))
    report.checks.append(check_expected_files(expected))
    report.checks.append(check_non_empty(output, expected))
    report.checks.append(
        check_token_budget(
            int(task.get("usage_tokens", 0) or 0),
            int(task.get("token_budget", 0) or 0),
        )
    )
    return report


# --------------------------------------------------------------------------
# LLM rubric scoring
# --------------------------------------------------------------------------

_JSON_OBJECT = re.compile(r"\{.*\}", re.S)


def build_scoring_prompt(task: Dict[str, Any], output: str) -> str:
    rubric_text = "\n".join(f"- {dim}: {RUBRIC[dim]}" for dim in DIMENSIONS)
   