```python
#!/usr/bin/env python3
"""regression run --from-trace

Samples completed tasks from the trace store, replays their inputs against the
current prompt/config in a sandbox, diffs the outputs against the stored
baseline, and fails the run on semantic drift beyond a threshold.

Usage:
    regression run --from-trace [--days N] [--per-day N] [--threshold F]
                                 [--sandbox DIR] [--out DIR] [--model M]
                                 [--dry-run] [--verbose]

Results are written to reports/regression/YYYY-MM-DD.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

DEFAULT_PER_DAY = 20
DEFAULT_DAYS = 1
DEFAULT_THRESHOLD = 0.15
DEFAULT_SEED = 20240101
TRACE_STORE = Path(os.environ.get("TRACE_STORE", ".traces"))
REPORTS_DIR = Path(os.environ.get("REGRESSION_REPORTS", "reports/regression"))
BASELINE_DIR = Path(os.environ.get("REGRESSION_BASELINES", ".baselines"))
SANDBOX_ENTRY = "sandbox_replay.py"


# --------------------------------------------------------------------------- #
# semantic diff
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> list[str]:
    return [t for t in text.lower().replace("\r", "").split() if t]


def _ngrams(tokens: Sequence[str], n: int = 3) -> set[tuple[str, ...]]:
    if len(tokens) < n:
        return {tuple(tokens)} if tokens else set()
    return {tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


def _jaccard(a: set[Any], b: set[Any]) -> float:
    if not a and not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def semantic_distance(baseline: str, candidate: str) -> float:
    """Return a 0..1 drift score. 0 == identical, 1 == completely different."""
    if baseline == candidate:
        return 0.0
    b_tokens, c_tokens = _tokenize(baseline), _tokenize(candidate)
    structural = _jaccard(_ngrams(b_tokens), _ngrams(c_tokens))
    length_delta = abs(len(b_tokens) - len(c_tokens)) / max(len(b_tokens), len(c_tokens), 1)
    return round(max(0.0, min(1.0, (1.0 - structural) * 0.85 + length_delta * 0.15)), 4)


# --------------------------------------------------------------------------- #
# trace sampling
# --------------------------------------------------------------------------- #
@dataclass
class TraceRecord:
    task_id: str
    day: str
    input: dict[str, Any]
    prompt_hash: str
    config_hash: str
    baseline_output: str
    baseline_at: str
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return hashlib.sha1(f"{self.task_id}:{self.day}".encode()).hexdigest()[:12]


def iter_trace_files(store: Path, days: int, today: date | None = None) -> Iterator[Path]:
    today = today or date.today()
    for offset in range(days):
        day = today - timedelta(days=offset)
        path = store / f"{day.isoformat()}.jsonl"
        if path.exists():
            yield path


def load_completed_traces(store: Path, days: int, today: date | None = None) -> list[TraceRecord]:
    records: list[TraceRecord] = []
    for path in iter_trace_files(store, days, today):
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("status") != "completed":
                    continue
                records.append(
                    TraceRecord(
                        task_id=str(obj["task_id"]),
                        day=obj.get("day") or path.stem,
                        input=obj.get("input") or {},
                        prompt_hash=obj.get("prompt_hash", ""),
                        config_hash=obj.get("config_hash", ""),
                        baseline_output=obj.get("output", ""),
                        baseline_at=obj.get("completed_at", ""),
                        meta=obj.get("meta") or {},
                    )
                )
    return records


def sample_per_day(records: Iterable[TraceRecord], per_day: int, seed: int) -> list[TraceRecord]:
    by_day: dict[str, list[TraceRecord]] = {}
    for rec in records:
        by_day.setdefault(rec.day, []).append(rec)
    rng = random.Random(seed)
    sampled: list[TraceRecord] = []
    for day in sorted(by_day):
        pool = sorted(by_day[day], key=lambda r: r.task_id)
        if len(pool) > per_day:
            pool = rng.sample(pool, per_day)
        sampled.extend(pool)
    return sampled


# --------------------------------------------------------------------------- #
# sandbox replay
# --------------------------------------------------------------------------- #
def prepare_sandbox(workdir: Path, prompt: str, config: dict[str, Any]) -> Path:
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "prompt.txt").write_text(prompt, encoding="utf-8")
    (workdir / "config.json").write_text(json.dumps(config, indent=2, sort_keys=True), encoding="utf-8")
    return workdir / SANDBOX_ENTRY


def replay_in_sandbox(
    workdir: Path,
    record: TraceRecord,
    timeout: int,
    runner: str | None = None,
) -> str:
    payload = workdir / "input.json"
    payload.write_text(json.dumps(record.input, indent=2, sort_keys=True), encoding="utf-8")
    cmd = runner or [sys.executable, str(workdir / SANDBOX_ENTRY)]
    try:
        proc = subprocess.run(
            cmd,
            cwd=workdir,
            input=json.dumps(record.input),
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "REGRESSION_SANDBOX": "1", "TASK_ID": record.task_id},
        )
    except subprocess.TimeoutExpired:
        return "<<timeout>>"
    except OSError as exc:  # pragma: no cover - environment dependent
        return f"<<error:{exc.__class__.__name__}>>"
    if proc.returncode != 0:
        return f"<<exit:{proc.returncode}>>"
    return proc.stdout


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
@dataclass
class CaseResult:
    task_id: str
    day: str
    drift: float
    passed: bool
    baseline_prompt_hash: str
    current_prompt_hash: str
    baseline_chars: int
    candidate_chars: int
    error: str | None = None


def run_from_trace(args: argparse.Namespace) -> int:
    today = date.today()
    store = Path(args.trace_store)
    records = load_completed_traces(store, args.days, today)
    if not records:
        print(f"no completed traces found in {store} for the last {args.days} day(s)", file=sys.stderr)
        return 2

    sampled = sample_per_day(records, args.per_day, args.seed)
    prompt = Path(args.prompt).read_text(encoding="utf-8") if args.prompt else ""
    config = json.loads(Path(args.config).read_text(encoding="utf-8")) if args.config else {}
    current_prompt_hash = hashlib.sha1(prompt.encode()).hexdigest()[:12]
    current_config_hash = hashlib.sha1(
        json.dumps(config, sort_keys=True).encode()
    ).hexdigest()[:12]

    root = Path(tempfile.mkdtemp(prefix="regression-sandbox-"))
    cases: list[CaseResult] = []
    started = time.time()
    try:
        for idx, rec in enumerate(sampled, start=1):
            if args.verbose:
                print(f"[{idx}/{len(sampled)}] replay {rec.task_id} ({rec.day})")
            workdir = prepare_sandbox(root / rec.key, prompt, config)
            output = replay_in_sandbox(workdir