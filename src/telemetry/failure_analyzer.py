```python
"""Failure analyzer.

Analyzes a batch of task runs, rolls up telemetry into task signatures, and
produces a structured report. Two behaviours are load-bearing here:

* An empty failure set is *not* an empty list. It yields a structured
  ``no_signal`` result carrying a synthetic advisory that names the
  highest-volume task signatures from the telemetry rollup as candidate
  improvement targets.
* A 100% success rate is never reported as a bare ``100.0``. It is reported
  alongside the sample size and a Wilson lower bound so that a 3-run batch
  and a 3000-run batch are not conflated.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

WILSON_Z = 1.9607622913467982  # 95% two-sided
ADVISORY_KIND = "candidate_improvement_target"
TOP_SIGNATURES = 5
SUCCESS_RATE_DECIMALS = 4


# --------------------------------------------------------------------------
# Data types
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRun:
    task_id: str
    signature: str
    failed: bool
    duration_ms: int = 0
    retries: int = 0


@dataclass(frozen=True)
class SignatureVolume:
    signature: str
    volume: int
    failure_rate: float


@dataclass
class AnalysisResult:
    status: str
    failed_tasks: int
    total_tasks: int
    success_rate: Optional[float]
    sample_size: int
    wilson_lower_bound: Optional[float]
    failures: List[Dict[str, Any]] = field(default_factory=list)
    advisories: List[Dict[str, Any]] = field(default_factory=list)
    rollup: List[SignatureVolume] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "failed_tasks": self.failed_tasks,
            "total_tasks": self.total_tasks,
            "success_rate": self.success_rate,
            "sample_size": self.sample_size,
            "wilson_lower_bound": self.wilson_lower_bound,
            "failures": list(self.failures),
            "advisories": list(self.advisories),
            "rollup": [
                {
                    "signature": v.signature,
                    "volume": v.volume,
                    "failure_rate": v.failure_rate,
                }
                for v in self.rollup
            ],
        }


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------


def wilson_lower_bound(successes: int, n: int, z: float = WILSON_Z) -> float:
    """Wilson score interval lower bound for a binomial proportion."""
    if n <= 0:
        return 0.0
    p = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    centre = p + z2 / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)
    return max(0.0, min(1.0, (centre - margin) / denom))


# --------------------------------------------------------------------------
# Telemetry rollup
# --------------------------------------------------------------------------


def rollup_signatures(runs: Sequence[TaskRun]) -> List[SignatureVolume]:
    """Aggregate runs by task signature, descending by volume."""
    volumes: Dict[str, int] = {}
    failures: Dict[str, int] = {}
    for run in runs:
        volumes[run.signature] = volumes.get(run.signature, 0) + 1
        if run.failed:
            failures[run.signature] = failures.get(run.signature, 0) + 1

    rollup = [
        SignatureVolume(
            signature=sig,
            volume=vol,
            failure_rate=(failures.get(sig, 0) / vol) if vol else 0.0,
        )
        for sig, vol in volumes.items()
    ]
    rollup.sort(key=lambda v: (-v.volume, v.signature))
    return rollup


# --------------------------------------------------------------------------
# Advisories
# --------------------------------------------------------------------------


def _candidate_target_advisories(rollup: Sequence[SignatureVolume]) -> List[Dict[str, Any]]:
    """Synthetic advisory naming the highest-volume signatures."""
    top = rollup[:TOP_SIGNATURES]
    if not top:
        return []
    return [
        {
            "kind": ADVISORY_KIND,
            "synthetic": True,
            "reason": "no_failures_recorded",
            "signatures": [v.signature for v in top],
            "volumes": [v.volume for v in top],
            "message": (
                "No failures recorded; highest-volume task signatures are "
                "candidate improvement targets: "
                + ", ".join(
                    f"{v.signature} (n={v.volume})" for v in top
                )
            ),
        }
    ]


# --------------------------------------------------------------------------
# Analyzer
# --------------------------------------------------------------------------


def analyze(
    runs: Iterable[TaskRun],
    *,
    z: float = WILSON_Z,
) -> AnalysisResult:
    """Analyze a batch of task runs.

    Returns a structured result. When ``failed_tasks == 0`` the result carries
    ``status='no_signal'`` plus a synthetic advisory over the telemetry rollup
    rather than an empty failure list.
    """
    materialized = list(runs)
    total = len(materialized)
    failed_runs = [r for r in materialized if r.failed]
    failed_tasks = len(failed_runs)
    successes = total - failed_tasks

    rollup = rollup_signatures(materialized)

    failures = [
        {
            "task_id": r.task_id,
            "signature": r.signature,
            "duration_ms": r.duration_ms,
            "retries": r.retries,
        }
        for r in failed_runs
    ]

    # --- empty failure set: structured no_signal, never a bare empty list ---
    if failed_tasks == 0:
        return AnalysisResult(
            status="no_signal",
            failed_tasks=0,
            total_tasks=total,
            success_rate=None if total == 0 else 1.0,
            sample_size=total,
            wilson_lower_bound=None if total == 0 else wilson_lower_bound(successes, total, z),
            failures=[],
            advisories=_candidate_target_advisories(rollup),
            rollup=rollup,
        )

    # --- guard: a perfect rate is never a bare 100.0 ---
    success_rate = successes / total if total else None
    lower = wilson_lower_bound(successes, total, z) if total else None

    advisories: List[Dict[str, Any]] = []
    if total and success_rate == 1.0:
        advisories.append(
            {
                "kind": "success_rate_qualifier",
                "message": (
                    f"100.0% success rate over n={total} samples; "
                    f"Wilson 95% lower bound {lower:.4f}"
                ),
                "sample_size": total,
                "wilson_lower_bound": lower,
            }
        )

    return AnalysisResult(
        status="ok",
        failed_tasks=failed_tasks,
        total_tasks=total,
        success_rate=success_rate,
        sample_size=total,
        wilson_lower_bound=lower,
        failures=failures,
        advisories=advisories,
        rollup=rollup,
    )
```