#!/usr/bin/env python3
"""Nightly regression harness for the eval suite.

Usage:
    eval run --suite core          # run the 30 pinned canonical tasks
    eval run --suite all           # run every locked case in evals/cases/*.yaml
    eval diff --last               # compare today's scores to the previous run
    eval baseline --set            # snapshot current outputs as the new baseline
    eval baseline --accept         # accept drifted outputs into the baseline
    eval run --suite all --golden  # CI mode: run on every prompt/model change

Results are appended to `eval/history.jsonl` (one JSON object per run) and, for
the locked suite, written to `evals/results/<timestamp>.json`.
The harness is wired into the deploy pipeline (see `deploy/hooks/post_deploy`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parent
EVAL_DIR = REPO_ROOT / "eval"
HISTORY_PATH = EVAL_DIR / "history.jsonl"
BASELINE_PATH = EVAL_DIR / "baselines.json"
KNOWLEDGE_BASE = EVAL_DIR / "knowledge_base.json"

CASES_DIR = REPO_ROOT / "evals" / "cases"
RESULTS_DIR = REPO_ROOT / "evals" / "results"
GOLDEN_BASELINE = REPO_ROOT / "evals" / "golden_baseline.json"

SUITE_SIZE = 30
LATENCY_MULTIPLIER = 2.0
TOKEN_MULTIPLIER = 1.5

ASSERTION_KINDS = ("exact", "regex", "jsonpath")


@dataclass
class TaskResult:
    task_id: str
    success: bool
    latency_ms: float
    baseline_latency_ms: float
    tokens: int
    baseline_tokens: int
    error: str | None = None


@dataclass
class Assertion:
    kind: str
    path: str = ""
    expected: Any = None


@dataclass
class Case:
    case_id: str
    path: str
    input: Any
    prompt: str
    model: str
    config: dict
    assertions: list[Assertion]
    max_latency_ms: float


@dataclass
class CaseResult:
    case_id: str
    success: bool
    latency_ms: float
    budget_ms: float
    output: Any
    failures: list[str] = field(default_factory=list)
    drift: bool = False


@dataclass
class RunRecord:
    run_id: str
    started_at: str
    finished_at: str
    suite: str
    build: str
    tasks: list[TaskResult] = field(default_factory=list)
    cases: list[CaseResult] = field(default_factory=list)
    pass_count: int = 0
    fail_count: int = 0
    score: float = 0.0
    mean_latency_ms: float = 0.0
    mean_tokens: float = 0.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def load_baseline() -> dict:
    if not BASELINE_PATH.exists():
        return {}
    return json.loads(BASELINE_PATH.read_text())


def select_pinned_tasks(suite: str, limit: int = SUITE_SIZE) -> list[str]:
    """Pick the `limit` highest-`seen_count` knowledge base entries."""
    if not KNOWLEDGE_BASE.exists():
        raise SystemExit(f"missing knowledge base: {KNOWLEDGE_BASE}")
    entries = json.loads(KNOWLEDGE_BASE.read_text())
    entries = [e for e in entries if suite == "core" or e.get("suite") == suite]
    entries.sort(key=lambda e: e.get("seen_count", 0), reverse=True)
    return [e["id"] for e in entries[:limit]]


def run_task(task_id: str, baseline: dict) -> TaskResult:
    base = baseline.get(task_id, {})
    base_latency = float(base.get("latency_ms", 0.0)) or 1.0
    base_tokens = int(base.get("tokens", 0)) or 1

    started = time.perf_counter()
    try:
        outcome = _invoke_build(task_id)
        latency = (time.perf_counter() - started) * 1000.0
        success = bool(outcome.get("success"))
        tokens = int(outcome.get("tokens", 0))
        error = outcome.get("error")
    except Exception as exc:  # noqa: BLE001
        latency = (time.perf_counter() - started) * 1000.0
        success, tokens, error = False, 0, f"{type(exc).__name__}: {exc}"

    return TaskResult(
        task_id=task_id,
        success=success,
        latency_ms=round(latency, 2),
        baseline_latency_ms=base_latency,
        tokens=tokens,
        baseline_tokens=base_tokens,
        error=error,
    )


def _invoke_build(task_id: str) -> dict:
    """Execute one canonical task against the current build."""
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-m", "eval.runner", "--task", task_id],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return {"success": False, "tokens": 0, "error": proc.stderr.strip()[:500]}
    return json.loads(proc.stdout or "{}")


def evaluate(result: TaskResult) -> bool:
    return (
        result.success
        and result.latency_ms < LATENCY_MULTIPLIER * result.baseline_latency_ms
        and result.tokens < TOKEN_MULTIPLIER * result.baseline_tokens
    )


# --------------------------------------------------------------------------
# Locked regression suite: evals/cases/*.yaml
# --------------------------------------------------------------------------


def _load_yaml(path: Path) -> dict:
    """Minimal YAML loader for the flat case schema (no external deps)."""
    try:
        import yaml  # type: ignore

        return yaml.safe_load(path.read_text()) or {}
    except ImportError:
        data: dict = {}
        for line in path.read_text().splitlines():
            if ":" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition(":")
                data[key.strip()] = value.strip().strip("'\"")
        return data


def _parse_assertions(raw: Iterable[dict]) -> list[Assertion]:
    assertions: list[Assertion] = []
    for item in raw or []:
        kind = item.get("kind", "exact")
        if kind not in ASSERTION_KINDS:
            raise SystemExit(f"unknown assertion kind '{kind}' (want one of {ASSERTION_KINDS})")
        assertions.append(
            Assertion(kind=kind, path=item.get("path", ""), expected=item.get("expected"))
        )
    return assertions


def load_cases() -> list[Case]:
    """Load every frozen case from `evals/cases/*.yaml`."""
    if not CASES_DIR.exists():
        raise SystemExit(f"missing case directory: {CASES_DIR}")
    cases: list[Case] = []
    for path in sorted(CASES_DIR.glob("*.yaml")):
        raw = _load_yaml(path)
        cases.append(
            Case(
                case_id=raw.get("id", path.stem),
                path=str(path),
                input=raw.get("input"),
                prompt=raw.get("prompt", ""),
                model=raw.get("model", os.environ.get("EVAL_MODEL", "default")),
                config=raw.get("config", {}) or {},
                assertions=_parse_assert