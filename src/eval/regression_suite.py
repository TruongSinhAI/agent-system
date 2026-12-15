#!/usr/bin/env python3
"""Nightly regression harness for the eval suite.

Usage:
    eval run --suite core          # run the 30 pinned canonical tasks
    eval diff --last               # compare today's scores to the previous run

Results are appended to `eval/history.jsonl` (one JSON object per run).
The harness is wired into the deploy pipeline (see `deploy/hooks/post_deploy`).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent
EVAL_DIR = REPO_ROOT / "eval"
HISTORY_PATH = EVAL_DIR / "history.jsonl"
BASELINE_PATH = EVAL_DIR / "baselines.json"
KNOWLEDGE_BASE = EVAL_DIR / "knowledge_base.json"

SUITE_SIZE = 30
LATENCY_MULTIPLIER = 2.0
TOKEN_MULTIPLIER = 1.5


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
class RunRecord:
    run_id: str
    started_at: str
    finished_at: str
    suite: str
    build: str
    tasks: list[TaskResult] = field(default_factory=list)
    pass_count: int = 0
    fail_count: int = 0
    score: float = 0.0
    mean_latency_ms: float = 0.0
    mean_tokens: float = 0.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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


def cmd_run(suite: str) -> int:
    baseline = load_baseline()
    task_ids = select_pinned_tasks(suite)
    if len(task_ids) != SUITE_SIZE:
        print(f"warning: suite '{suite}' pinned {len(task_ids)} tasks, expected {SUITE_SIZE}")

    record = RunRecord(
        run_id=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        started_at=_now(),
        finished_at="",
        suite=suite,
        build=os.environ.get("BUILD_SHA", "unknown"),
    )

    for task_id in task_ids:
        res = run_task(task_id, baseline)
        ok = evaluate(res)
        record.tasks.append(res)
        record.pass_count += int(ok)
        record.fail_count += int(not ok)
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {task_id} {res.latency_ms:.0f}ms {res.tokens}tok {res.error or ''}")

    record.finished_at = _now()
    record.score = round(record.pass_count / max(1, len(record.tasks)), 4)
    record.mean_latency_ms = round(statistics.mean(t.latency_ms for t in record.tasks), 2)
    record.mean_tokens = round(statistics.mean(t.tokens for t in record.tasks), 2)

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    with HISTORY_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(record)) + "\n")

    print(f"\nsuite={suite} score={record.score:.2%} "
          f"pass={record.pass_count} fail={record.fail_count} -> {HISTORY_PATH}")
    return 0 if record.fail_count == 0 else 1


def read_history() -> list[dict]:
    if not HISTORY_PATH.exists():
        return []
    return [json.loads(line) for line in HISTORY_PATH.read_text().splitlines() if line.strip()]


def cmd_diff() -> int:
    history = read_history()
    if len(history) < 2:
        print("not enough runs to diff (need at least 2)")
        return 1

    today, previous = history[-1], history[-2]
    print(f"comparing {today['run_id']} vs {previous['run_id']}\n")
    print(f"{'metric':<22}{'prev':>12}{'now':>12}{'delta':>12}")
    for key in ("score", "mean_latency_ms", "mean_tokens", "pass_count", "fail_count"):
        prev, now = previous.get(key, 0), today.get(key, 0)
        delta = now - prev
        flag = "" if delta == 0 else ("  +" if delta > 0 else "  ")
        print(f"{key:<22}{prev:>12}{now:>12}{flag}{delta:>10}")

    prev_by_id = {t["task_id"]: t for t in previous["tasks"]}
    regressions = []
    for task in today["tasks"]:
        before = prev_by_id.get(task["task_id"])
        if before is None:
            continue
        if before["success"] and not task["success"]:
            regressions.append(f"{task['task_id']}: success -> failure")
        elif task["latency_ms"] > LATENCY_MULTIPLIER * before["latency_ms"]:
            regressions.append(
                f"{task['task_id']}: latency {before['latency_ms']:.0f} -> {task['latency_ms']:.0f}ms")
        elif task["tokens"] > TOKEN_MULTIPLIER * before["tokens"]:
            regressions.append(
                f"{task['task_id']}: tokens {