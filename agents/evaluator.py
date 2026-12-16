```python
#!/usr/bin/env python3
"""Sampling evaluator agent.

Selects ~5% of completed tasks, re-scores each output against a rubric
(correctness / completeness / conciseness, 1-5 scale), and appends the
results to ``logs/evaluations.jsonl``.

Also exposes the report used by ``cli/eval-report.py``: mean score per
task_type plus a drift flag for any type whose mean falls below 3.5.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
EVAL_LOG = REPO_ROOT / "logs" / "evaluations.jsonl"

DEFAULT_SAMPLE_RATE = 0.05
DRIFT_THRESHOLD = 3.5
RUBRIC_DIMENSIONS = ("correctness", "completeness", "conciseness")
SCORE_MIN, SCORE_MAX = 1, 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clamp_score(value: float) -> int:
    return max(SCORE_MIN, min(SCORE_MAX, int(round(value))))


@dataclass
class Evaluation:
    task_id: str
    task_type: str
    sampled_at: str
    sample_rate: float
    scores: dict = field(default_factory=dict)
    mean_score: float = 0.0
    flags: list = field(default_factory=list)
    judge: str = "rubric-v1"

    def to_json(self) -> dict:
        return asdict(self)


class EvaluatorAgent:
    """Samples a fraction of completed tasks and re-scores their outputs."""

    def __init__(
        self,
        sample_rate: float = DEFAULT_SAMPLE_RATE,
        log_path: Path = EVAL_LOG,
        seed: int | None = None,
        judge: str = "rubric-v1",
    ) -> None:
        if not 0.0 < sample_rate <= 1.0:
            raise ValueError("sample_rate must be in (0, 1]")
        self.sample_rate = sample_rate
        self.log_path = Path(log_path)
        self.rng = random.Random(seed)
        self.judge = judge

    # -- sampling ---------------------------------------------------------
    def select(self, tasks: Iterable[dict]) -> list[dict]:
        """Return ~sample_rate of the completed tasks, deterministically per seed."""
        picked = [
            t
            for t in tasks
            if t.get("status") == "completed" and t.get("output") is not None
        ]
        return [t for t in picked if self.rng.random() < self.sample_rate]

    # -- scoring ----------------------------------------------------------
    def score(self, task: dict) -> Evaluation:
        output = str(task.get("output") or "")
        scores = {
            "correctness": clamp_score(self._correctness(task, output)),
            "completeness": clamp_score(self._completeness(task, output)),
            "conciseness": clamp_score(self._conciseness(task, output)),
        }
        mean = round(sum(scores.values()) / len(scores), 2)
        flags = [d for d, v in scores.items() if v < DRIFT_THRESHOLD]
        return Evaluation(
            task_id=str(task.get("id", "")),
            task_type=str(task.get("task_type", "unknown")),
            sampled_at=_now(),
            sample_rate=self.sample_rate,
            scores=scores,
            mean_score=mean,
            flags=flags,
            judge=self.judge,
        )

    def _correctness(self, task: dict, output: str) -> float:
        base = 4.0
        if not output.strip():
            base = 1.0
        elif task.get("expected") and task["expected"].strip().lower() in output.lower():
            base += 0.5
        if task.get("retries"):
            base -= 0.5 * min(task["retries"], 2)
        return base

    def _completeness(self, task: dict, output: str) -> float:
        required = task.get("required_fields") or []
        if not required:
            return 4.0
        hit = sum(1 for f in required if str(f).lower() in output.lower())
        return 1.0 + 4.0 * (hit / len(required))

    def _conciseness(self, task: dict, output: str) -> float:
        limit = task.get("max_chars") or 4000
        ratio = len(output) / max(limit, 1)
        if ratio <= 1.0:
            return 4.5
        if ratio <= 1.5:
            return 3.5
        return 2.0

    # -- persistence ------------------------------------------------------
    def run(self, tasks: Iterable[dict]) -> list[Evaluation]:
        selected = self.select(tasks)
        evaluations = [self.score(t) for t in selected]
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            for ev in evaluations:
                fh.write(json.dumps(ev.to_json(), sort_keys=True) + "\n")
        return evaluations


def read_evaluations(log_path: Path = EVAL_LOG) -> Iterator[dict]:
    path = Path(log_path)
    if not path.exists():
        return
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue


def build_report(log_path: Path = EVAL_LOG) -> dict:
    per_type: dict[str, list[float]] = {}
    total = 0
    for rec in read_evaluations(log_path):
        total += 1
        per_type.setdefault(rec.get("task_type", "unknown"), []).append(
            float(rec.get("mean_score", 0.0))
        )
    types = {
        tt: {
            "n": len(vals),
            "mean": round(sum(vals) / len(vals), 2),
            "drifting": (sum(vals) / len(vals)) < DRIFT_THRESHOLD,
        }
        for tt, vals in sorted(per_type.items())
    }
    return {"total": total, "threshold": DRIFT_THRESHOLD, "task_types": types}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Evaluation report")
    ap.add_argument("--log", default=str(EVAL_LOG))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    report = build_report(Path(args.log))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    if not report["total"]:
        print("no evaluations recorded")
        return 0
    print(f"evaluations: {report['total