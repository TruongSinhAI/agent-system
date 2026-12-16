```python
#!/usr/bin/env python3
"""agent audit -- independent verification pass over completed tasks.

Samples 10% of completed tasks and re-checks each one for:
  (a) output non-empty and schema-valid
  (b) output addresses the stated intent (LLM-as-judge, 0-1 relevance)
  (c) no truncated / placeholder text
  (d) every tool call returned a non-error payload

Writes reports/audit-YYYYMMDD.json and prints a summary table.
Exit code 1 when the aggregate pass_rate is below 95%.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

SAMPLE_FRACTION = 0.10
PASS_RATE_THRESHOLD = 0.95
REPORT_DIR = Path("reports")
PLACEHOLDER_PATTERNS = (
    r"\bTODO\b",
    r"\bTBD\b",
    r"\bFIXME\b",
    r"\blorem ipsum\b",
    r"\.\.\.\s*\(truncated\)",
    r"\[insert .+ here\]",
    r"<placeholder>",
    r"^\s*$",
)
TRUNCATION_PATTERNS = (
    r"\.\.\.$",
    r"[,:;]$",
    r"\b(was cut off|cut off here)\b",
)
REQUIRED_OUTPUT_FIELDS = ("text",)


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------
@dataclass
class Task:
    task_id: str
    task_type: str
    intent: str
    output: Dict[str, Any]
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    completed_at: Optional[datetime] = None


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class AuditRecord:
    task_id: str
    task_type: str
    relevance: float
    checks: List[CheckResult]
    passed: bool

    @property
    def failed(self) -> List[str]:
        return [c.name for c in self.checks if not c.passed]

    def to_json(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "relevance": round(self.relevance, 4),
            "passed": self.passed,
            "failed_checks": self.failed,
            "checks": [{"name": c.name, "passed": c.passed, "detail": c.detail} for c in self.checks],
        }


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------
def check_schema(task: Task) -> CheckResult:
    if not isinstance(task.output, dict):
        return CheckResult("schema", False, "output is not an object")
    missing = [f for f in REQUIRED_OUTPUT_FIELDS if f not in task.output]
    if missing:
        return CheckResult("schema", False, f"missing fields: {missing}")
    text = task.output.get("text")
    if not isinstance(text, str) or not text.strip():
        return CheckResult("schema", False, "output.text empty or not a string")
    return CheckResult("schema", True)


def check_non_empty(task: Task) -> CheckResult:
    text = task.output.get("text") if isinstance(task.output, dict) else None
    if not isinstance(text, str) or not text.strip():
        return CheckResult("non_empty", False, "output.text is empty")
    return CheckResult("non_empty", True)


def check_placeholders(task: Task) -> CheckResult:
    text = (task.output.get("text") or "") if isinstance(task.output, dict) else ""
    hits = [p for p in PLACEHOLDER_PATTERNS if re.search(p, text, re.IGNORECASE | re.MULTILINE)]
    if hits:
        return CheckResult("no_placeholder", False, f"matched: {hits}")
    trunc = [p for p in TRUNCATION_PATTERNS if re.search(p, text.rstrip())]
    if trunc:
        return CheckResult("no_truncation", False, f"looks truncated: {trunc}")
    return CheckResult("no_placeholder", True)


def check_tool_calls(task: Task) -> CheckResult:
    bad = [tc.get("name", "?") for tc in task.tool_calls if tc.get("error") or tc.get("status") == "error"]
    if bad:
        return CheckResult("tool_payloads", False, f"error payloads from: {bad}")
    if not task.tool_calls:
        return CheckResult("tool_payloads", True, "no tool calls")
    return CheckResult("tool_payloads", True)


# --------------------------------------------------------------------------
# LLM-as-judge relevance scoring
# --------------------------------------------------------------------------
JUDGE_PROMPT = """You are a strict evaluator.
Task intent: {intent}
Agent output: {output}

Does the output actually address the stated intent?
Answer with a single number between 0 and 1 (1 = fully addresses, 0 = unrelated).
Return only the number."""


def relevance_judge(task: Task, llm: Callable[[str], str]) -> float:
    prompt = JUDGE_PROMPT.format(
        intent=task.intent,
        output=str(task.output.get("text", ""))[:4000],
    )
    raw = llm(prompt)
    match = re.search(r"0(?:\.\d+)?|1(?:\.0+)?|\.\d+", str(raw))
    if not match:
        return 0.0
    score = float(match.group(0))
    return max(0.0, min(1.0, score))


def default_llm(prompt: str) -> str:
    """Fallback judge used when no judge model is configured."""
    return "0.0"


# --------------------------------------------------------------------------
# sampling
# --------------------------------------------------------------------------
def parse_window(spec: str) -> timedelta:
    m = re.fullmatch(r"(\d+)([mhdw])", spec.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError(f"invalid window {spec!r}; use e.g. 7d, 12h, 30m, 2w")
    n, unit = int(m.group(1)), m.group(2)
    return {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}[unit]


def sample_tasks(tasks: Sequence[Task], fraction: float = SAMPLE_FRACTION, seed: Optional[int] = None) -> List[Task]:
    if not tasks:
        return []
    n = max(1, round(len(tasks) * fraction))
    if n >= len(tasks):
        return list(tasks)
    import random

    rng = random.Random(seed)
    return rng.sample(list(tasks), n)


# --------------------------------------------------------------------------
# audit run
# --------------------------------------------------------------------------
def run_audit(
    tasks: Sequence[Task],
    min_score: float,
    llm: Callable[[str], str] = default_llm,
    seed: Optional[int] = None,
) -> List[AuditRecord]:
    records: List[AuditRecord] = []
    for task in sample_tasks(tasks, SAMPLE_FRACTION, seed):
        checks = [check_non_empty(task), check_schema(task), check_placeholders(task), check_tool_calls(task)]
        score = relevance_judge(task, llm)
        if score < min_score:
            checks.append(CheckResult("relevance", False, f"{score:.2f} < {min_score:.2f}"))
        else:
            checks.append(CheckResult("relevance", True, f"{score:.2f}"))
        records.append(AuditRecord(task.task_id, task.task_type, score, checks, all(c.passed for c in checks)))
    return records


def summarize(records: Sequence[AuditRecord]) -> Dict[str, Dict[str, Any]]:
    by_type: Dict[str, List[AuditRecord]] = {}
    for r in records:
        by_type.setdefault(r.task_type, []).append(r)
    out: Dict[str, Dict[str, Any]] = {}
    for ttype, rs in sorted(by_type.items()):
        scores = [r.relevance for r in rs]
        out[ttype] = {
            "sampled_n": len(rs),
            "pass_rate": sum(r.passed for r in rs) / len(rs),
            "mean_relevance": sum(scores) / len(scores) if scores else 0.0,
        }
    return