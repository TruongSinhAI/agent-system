```python
#!/usr/bin/env python3
"""
RegressionAgent — replay historical production tasks against the current
prompts / tools / models and diff the outcome against what was stored.

CLI
---
  agent replay --from metrics/daily/ --sample 25
  agent replay --report
  agent replay --install-cron

Failures are appended to regression/failures.jsonl.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime as _dt
import difflib
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

METRICS_DIR_DEFAULT = Path("metrics/daily")
FAILURES_PATH_DEFAULT = Path("regression/failures.jsonl")
SANDBOX_ROOT_DEFAULT = Path(".sandbox/regression")
CRON_TAG = "agent-replay"
CRON_SCHEDULE = "17 3 * * *"  # 03:17 daily


@dataclass
class RegressionConfig:
    metrics_dir: Path = METRICS_DIR_DEFAULT
    failures_path: Path = FAILURES_PATH_DEFAULT
    sandbox_root: Path = SANDBOX_ROOT_DEFAULT
    sample_size: int = 25
    seed: Optional[int] = None
    timeout_s: int = 120
    keep_sandbox: bool = False
    diff_context_lines: int = 3


# --------------------------------------------------------------------------
# Task records
# --------------------------------------------------------------------------

@dataclass
class HistoricalTask:
    """One recorded production task, exactly as it was executed then."""
    task_id: str
    task_type: str
    recorded_at: str
    model: str
    prompt_version: str
    tools: List[str]
    inputs: Dict[str, Any]
    expected_outcome: Dict[str, Any]
    source_file: str = ""

    @property
    def fingerprint(self) -> str:
        blob = json.dumps(
            {"id": self.task_id, "type": self.task_type, "in": self.inputs},
            sort_keys=True,
        ).encode()
        return hashlib.sha1(blob).hexdigest()[:12]


def _load_json_records(path: Path) -> Iterator[Dict[str, Any]]:
    if path.suffix in (".jsonl", ".ndjson"):
        with path.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as exc:
                    print(f"[warn] {path}:{lineno} unreadable: {exc}", file=sys.stderr)
    elif path.suffix == ".json":
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data = data.get("tasks", [])
        for rec in data:
            yield rec
    elif path.suffix == ".csv":
        with path.open("r", encoding="utf-8", newline="") as fh:
            for rec in csv.DictReader(fh):
                yield dict(rec)
    else:
        print(f"[warn] skipping unknown format {path.name}", file=sys.stderr)


def load_tasks(metrics_dir: Path) -> List[HistoricalTask]:
    tasks: List[HistoricalTask] = []
    for path in sorted(metrics_dir.rglob("*")):
        if not path.is_file() or path.suffix not in (".jsonl", ".json", ".csv", ".ndjson"):
            continue
        for rec in _load_json_records(path):
            try:
                tasks.append(
                    HistoricalTask(
                        task_id=str(rec.get("task_id") or rec.get("id") or path.stem),
                        task_type=str(rec.get("task_type") or rec.get("type") or "unknown"),
                        recorded_at=str(rec.get("recorded_at") or rec.get("ts") or ""),
                        model=str(rec.get("model") or ""),
                        prompt_version=str(rec.get("prompt_version") or ""),
                        tools=list(rec.get("tools") or []),
                        inputs=dict(rec.get("inputs") or {}),
                        expected_outcome=dict(rec.get("expected_outcome") or rec.get("outcome") or {}),
                        source_file=str(path),
                    )
                )
            except Exception as exc:  # malformed record — skip, never crash a run
                print(f"[warn] {path}: {exc}", file=sys.stderr)
    return tasks


# --------------------------------------------------------------------------
# Stratified sampling
# --------------------------------------------------------------------------

def stratified_sample(tasks: Sequence[HistoricalTask], n: int,
                      seed: Optional[int] = None) -> List[HistoricalTask]:
    """Sample n tasks, proportional to task_type, at least 1 per type seen."""
    if n <= 0 or not tasks:
        return []
    by_type: Dict[str, List[HistoricalTask]] = defaultdict(list)
    for t in tasks:
        by_type[t.task_type].append(t)

    rng = random.Random(seed)
    total = len(tasks)
    types = sorted(by_type)

    # Largest-remainder apportionment so strata sums to exactly n.
    quotas: Dict[str, int] = {}
    remainders: List[Tuple[float, str]] = []
    for t in types:
        exact = n * len(by_type[t]) / total
        base = min(int(exact), len(by_type[t]))
        quotas[t] = base
        remainders.append((exact - base, t))
    assigned = sum(quotas.values())
    for _, t in sorted(remainders, key=lambda x: (-x[0], x[1])):
        if assigned >= n:
            break
        if quotas[t] < len(by_type[t]):
            quotas[t] += 1
            assigned += 1

    picked: List[HistoricalTask] = []
    for t in types:
        pool = sorted(by_type[t], key=lambda x: x.task_id)
        k = min(quotas[t], n - len(picked))
        picked.extend(rng.sample(pool, k) if k < len(pool) else pool)
    rng.shuffle(picked)
    return picked[:n]


# --------------------------------------------------------------------------
# Sandbox execution
# --------------------------------------------------------------------------

@dataclass
class ReplayResult:
    task_id: str
    ok: bool
    outcome: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    duration_ms: int = 0
    sandbox: str = ""


def run_in_sandbox(task: HistoricalTask, cfg: RegressionConfig) -> ReplayResult:
    """Re-execute a recorded task in an isolated directory with its inputs."""
    run_id = f"{task.task_id}-{task.fingerprint}"
    box = cfg.sandbox_root / run_id
    box.mkdir(parents=True, exist_ok=True)
    (box / "inputs.json").write_text(json.dumps(task.inputs, indent=2, sort_keys=True),
                                     encoding="utf-8")

    started = _dt.datetime.now(_dt.timezone.utc)
    cmd = [
        sys.executable, "-m", "agent.runner",
        "--task-type", task.task_type,
        "--inputs", str(box / "inputs.json"),
        "--tools", ",".join(task.tools),
        "--model", task.model,
        "--prompt-version", task.prompt_version,
    ]
    try:
        proc = subprocess.run(cmd, cwd=box, capture_output=True, text=True,
                              timeout=cfg.timeout_s)
        raw = proc.stdout.strip()
        outcome = json.loads(raw) if raw else {}
        ok = proc.returncode == 0
        error = "" if ok else (proc.stderr or f"exit {proc.returncode}").strip()
    except subprocess.TimeoutExpired:
        ok, outcome, error = False, {}, f"timeout after {cfg.timeout_s}s"
    except json.JSONDecodeError as exc:
        ok, outcome, error = False, {}, f"unparsable runner output: {exc}"
    except FileNotFoundError as exc:
        ok, outcome, error = False, {}, f"runner missing: {exc}"

    duration = int((_dt.datetime.now(_dt.timezone.utc) - started).total_seconds() * 1000)
    if not cfg.keep_sandbox:
        shutil.rmtree(box, ignore_errors=True)
    return ReplayResult(task.task_id, ok, outcome, error,