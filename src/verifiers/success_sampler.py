"""Independent verification sampler.

After each successful task, a deterministic hash of ``task_id`` decides whether
the task is audited: 5% of all tasks, 100% of tasks tagged ``high_risk``.
The verifier re-checks the output against a per-task-type checklist and
appends ``{task_id, verdict, score, reason}`` to ``metrics/verification.jsonl``.
A daily ``verified_success_rate`` metric is emitted alongside the existing
self-reported success rate.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

VERIFICATION_PATH = Path("metrics/verification.jsonl")
METRICS_PATH = Path("metrics/daily.jsonl")

AUDIT_RATE = 0.05
HIGH_RISK_RATE = 1.0

ERROR_STRINGS: Sequence[str] = (
    "Traceback (most recent call last)",
    "ERROR",
    "Error:",
    "Exception",
    "FAILED",
    "Fatal",
)


# --------------------------------------------------------------------------- #
# Sampling
# --------------------------------------------------------------------------- #
def _digest(task_id: str) -> int:
    return int.from_bytes(
        hashlib.blake2b(str(task_id).encode("utf-8"), digest_size=8).digest(),
        "big",
    )


def should_audit(task_id: str, tags: Iterable[str] = ()) -> bool:
    """Deterministic audit selection: 100% for high_risk, otherwise 5%."""
    tags = {str(t).lower() for t in tags}
    rate = HIGH_RISK_RATE if "high_risk" in tags else AUDIT_RATE
    # Uniform bucket in [0, 1) derived from the task id hash.
    bucket = (_digest(task_id) % 10000) / 10000.0
    return bucket < rate


# --------------------------------------------------------------------------- #
# Checklist
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Check:
    name: str
    weight: float
    fn: Callable[[Mapping[str, Any]], Optional[str]]


def _check_non_empty_output(result: Mapping[str, Any]) -> Optional[str]:
    out = result.get("output")
    if out is None or (isinstance(out, (str, list, dict)) and len(out) == 0):
        return "output is empty"
    if isinstance(out, str) and not out.strip():
        return "output is blank"
    return None


def _check_artifact_exists(result: Mapping[str, Any]) -> Optional[str]:
    artifact = result.get("artifact")
    if artifact is None:
        return None  # task type declares no artifact
    if not Path(str(artifact)).exists():
        return f"expected artifact missing: {artifact}"
    return None


def _check_no_error_strings(result: Mapping[str, Any]) -> Optional[str]:
    out = result.get("output")
    text = out if isinstance(out, str) else json.dumps(out, default=str)
    for needle in ERROR_STRINGS:
        if needle in text:
            return f"output contains error marker {needle!r}"
    return None


def _check_schema_valid(result: Mapping[str, Any]) -> Optional[str]:
    schema = result.get("schema")
    if not schema:
        return None
    payload = result.get("payload")
    if not isinstance(payload, Mapping):
        return "payload is not an object"
    for key in schema.get("required", ()):  # type: ignore[union-attr]
        if key not in payload:
            return f"schema field missing: {key}"
    for key, expected in (schema.get("types", {}) or {}).items():  # type: ignore
        if key in payload and not isinstance(payload[key], expected):
            return f"schema type mismatch for {key}"
    return None


BASE_CHECKS: Dict[str, List[Check]] = {
    "default": [
        Check("non_empty_output", 0.3, _check_non_empty_output),
        Check("artifact_exists", 0.3, _check_artifact_exists),
        Check("no_error_strings", 0.2, _check_no_error_strings),
        Check("schema_valid", 0.2, _check_schema_valid),
    ]
}

TASK_TYPE_CHECKS: Dict[str, List[Check]] = {
    "extract": BASE_CHECKS["default"],
    "transform": BASE_CHECKS["default"],
    "generate": BASE_CHECKS["default"],
    "deploy": BASE_CHECKS["default"] + [
        Check("artifact_exists", 0.4, _check_artifact_exists),
    ],
}


def checks_for(task_type: str) -> List[Check]:
    return TASK_TYPE_CHECKS.get(task_type, BASE_CHECKS["default"])


# --------------------------------------------------------------------------- #
# Verifier
# --------------------------------------------------------------------------- #
@dataclass
class VerificationResult:
    task_id: str
    verdict: str
    score: float
    reason: str

    def to_record(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "verdict": self.verdict,
            "score": self.score,
            "reason": self.reason,
        }


def verify(task_id: str, task_type: str, result: Mapping[str, Any]) -> VerificationResult:
    failures: List[str] = []
    score = 0.0
    for check in checks_for(task_type):
        reason = check.fn(result)
        if reason is None:
            score += check.weight
        else:
            failures.append(f"{check.name}: {reason}")
    verdict = "pass" if not failures else ("warn" if score >= 0.5 else "fail")
    return VerificationResult(
        task_id=task_id,
        verdict=verdict,
        score=round(min(score, 1.0), 4),
        reason="; ".join(failures) if failures else "all checks passed",
    )


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def append_verification(record: Mapping[str, Any], path: Path = VERIFICATION_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def read_verifications(path: Path = VERIFICATION_PATH) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# --------------------------------------------------------------------------- #
# Daily metric
# --------------------------------------------------------------------------- #
def verified_success_rate(day: Optional[str] = None) -> float:
    """Share of audited tasks whose verdict is 'pass' for the given day."""
    day = day or datetime.now(timezone.utc).date().isoformat()
    rows = [r for r in read_verifications() if str(r.get("day", day)) == day]
    if not rows:
        return 0.0
    passed = sum(1 for r in rows if r.get("verdict") == "pass")
    return round(passed / len(rows), 4)


def emit_daily_metrics(day: Optional[str] = None, self_reported_rate: float = 0.0) -> Dict[str, Any]:
    day = day or datetime.now(timezone.utc).date().isoformat()
    metrics = {
        "day": day,
        "verified_success_rate": verified_success_rate(day),
        "self_reported_success_rate": round(float(self_reported_rate), 4),
    }
    METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with METRICS_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(metrics, sort_keys=True) + "\n")
    return metrics


# --------------------------------------------------------------------------- #
# Hook used by the task runner after a successful task
# --------------------------------------------------------------------------- #
def on_task_success(
    task_id: str,
    task_type: str,
    result: Mapping[str, Any],
    tags: Iterable[str]