"""Golden regression suite for the build/eval pipeline.

`eval build` samples 50 stratified tasks (stratified by task type) from the task
history and freezes them as fixtures under ``tests/golden/cases/*.json``, each
carrying its expected output and its allowed side-effect set.

`eval run` replays those fixtures against the current build and emits a
pass/fail matrix plus a per-case latency delta.

The suite is wired as a pre-deploy gate: it blocks on any regression (failed
case, missing/extra side effect, or output mismatch) or on a p95 latency
increase greater than 20% relative to the recorded baseline.
"""

from __future__ import annotations

import json
import os
import random
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

GOLDEN_DIR = Path("tests/golden/cases")
BASELINE_FILE = Path("tests/golden/baseline.json")
SAMPLE_SIZE = 50
LATENCY_P95_TOLERANCE = 0.20


@dataclass(frozen=True)
class Task:
    id: str
    type: str
    payload: Mapping[str, object]
    latency_ms: float = 0.0


@dataclass(frozen=True)
class GoldenCase:
    id: str
    type: str
    payload: Mapping[str, object]
    expected_output: object
    allowed_side_effects: Tuple[str, ...]
    baseline_latency_ms: float
    baseline_p95_latency_ms: float

    @classmethod
    def from_json(cls, raw: Mapping[str, object]) -> "GoldenCase":
        return cls(
            id=str(raw["id"]),
            type=str(raw["type"]),
            payload=dict(raw.get("payload", {})),
            expected_output=raw.get("expected_output"),
            allowed_side_effects=tuple(raw.get("allowed_side_effects", ())),
            baseline_latency_ms=float(raw.get("baseline_latency_ms", 0.0)),
            baseline_p95_latency_ms=float(raw.get("baseline_p95_latency_ms", 0.0)),
        )

    def to_json(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "type": self.type,
            "payload": dict(self.payload),
            "expected_output": self.expected_output,
            "allowed_side_effects": list(self.allowed_side_effects),
            "baseline_latency_ms": self.baseline_latency_ms,
            "baseline_p95_latency_ms": self.baseline_p95_latency_ms,
        }


@dataclass
class CaseResult:
    id: str
    type: str
    passed: bool
    latency_ms: float
    latency_delta_ms: float
    latency_delta_pct: float
    reasons: List[str] = field(default_factory=list)

    def to_row(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "type": self.type,
            "status": "PASS" if self.passed else "FAIL",
            "latency_ms": round(self.latency_ms, 3),
            "delta_ms": round(self.latency_delta_ms, 3),
            "delta_pct": round(self.latency_delta_pct * 100.0, 2),
            "reasons": self.reasons,
        }


def stratified_sample(tasks: Sequence[Task], size: int = SAMPLE_SIZE, seed: int = 0) -> List[Task]:
    """Sample ``size`` tasks, proportionally allocated per task type."""
    if not tasks:
        return []
    rng = random.Random(seed)
    by_type: Dict[str, List[Task]] = {}
    for task in tasks:
        by_type.setdefault(task.type, []).append(task)

    total = len(tasks)
    quotas: Dict[str, int] = {}
    allocated = 0
    for type_name, bucket in sorted(by_type.items()):
        quota = min(len(bucket), int(size * len(bucket) / total))
        quotas[type_name] = quota
        allocated += quota

    # Distribute any remainder to the largest buckets so the sample hits `size`.
    remaining = size - allocated
    for type_name in sorted(by_type, key=lambda t: len(by_type[t]), reverse=True):
        if remaining <= 0:
            break
        if quotas[type_name] < len(by_type[type_name]):
            quotas[type_name] += 1
            remaining -= 1

    sampled: List[Task] = []
    for type_name, quota in quotas.items():
        bucket = sorted(by_type[type_name], key=lambda t: t.id)
        sampled.extend(rng.sample(bucket, min(quota, len(bucket))))
    rng.shuffle(sampled)
    return sampled[:size]


def eval_build(
    tasks: Sequence[Task],
    run_task: Callable[[Task], Tuple[object, Iterable[str], float]],
    out_dir: Path = GOLDEN_DIR,
    size: int = SAMPLE_SIZE,
    seed: int = 0,
) -> List[GoldenCase]:
    """Freeze a stratified sample of history as golden fixtures."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cases: List[GoldenCase] = []
    for task in stratified_sample(tasks, size=size, seed=seed):
        output, side_effects, latency_ms = run_task(task)
        case = GoldenCase(
            id=task.id,
            type=task.type,
            payload=task.payload,
            expected_output=output,
            allowed_side_effects=tuple(sorted(set(side_effects))),
            baseline_latency_ms=latency_ms,
            baseline_p95_latency_ms=latency_ms,
        )
        cases.append(case)
        (out_dir / f"{task.id}.json").write_text(json.dumps(case.to_json(), indent=2, sort_keys=True))
    return cases


def load_cases(golden_dir: Path = GOLDEN_DIR) -> List[GoldenCase]:
    if not golden_dir.is_dir():
        return []
    cases = []
    for path in sorted(golden_dir.glob("*.json")):
        cases.append(GoldenCase.from_json(json.loads(path.read_text())))
    return cases


def eval_run(
    run_task: Callable[[Task], Tuple[object, Iterable[str], float]],
    golden_dir: Path = GOLDEN_DIR,
) -> List[CaseResult]:
    """Replay golden fixtures against the current build."""
    results: List[CaseResult] = []
    for case in load_cases(golden_dir):
        task = Task(id=case.id, type=case.type, payload=case.payload)
        output, side_effects, latency_ms = run_task(task)
        reasons: List[str] = []
        if output != case.expected_output:
            reasons.append("output mismatch")
        actual_effects = set(side_effects)
        allowed = set(case.allowed_side_effects)
        missing = allowed - actual_effects
        extra = actual_effects - allowed
        if missing:
            reasons.append(f"missing side effects: {sorted(missing)}")
        if extra:
            reasons.append(f"unexpected side effects: {sorted(extra)}")

        delta_ms = latency_ms - case.baseline_latency_ms
        baseline = case.baseline_latency_ms or 1e-9
        delta_pct = delta_ms / baseline
        results.append(
            CaseResult(
                id=case.id,
                type=case.type,
                passed=not reasons,
                latency_ms=latency_ms,
                latency_delta_ms=delta_ms,
                latency_delta_pct=delta_pct,
                reasons=reasons,
            )
        )
    return results


def p95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return ordered[idx]


def pre_deploy_gate(results: Sequence[CaseResult]) -> Tuple[bool, List[str]]:
    """Block on any regression or >20% p95 latency increase."""
    blockers: List[str] = []
    failures = [r for r in results if not r.passed]
    for result in failures:
        blockers.append(f"regression {result.id} ({result.type}): {'; '.join(result.reasons)}")

    current_p95 = p95([r.latency_ms for r in results])
    baseline_p95 = p95([r.baseline_latency_ms if