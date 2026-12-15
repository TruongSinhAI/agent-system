```python
"""Independent verification layer for task execution.

Every task run produces a *declared* success flag from the executor itself.
This module adds a cheap, independent post-hoc check so that the headline
100.0% success rate is falsifiable rather than self-reported.

For each task we run three cheap checks:

  1. output schema validation   -- the declared result must match a schema
  2. expected-artifact existence -- every declared side-effect file must exist
  3. side-effect assertions      -- declared mutations must be observable

Each check yields {declared_success, verified_success, agreement}.
Aggregate reporting exposes both rates plus `disagreement_rate`, and an
alert is raised whenever disagreement_rate > 2%.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

DISAGREEMENT_THRESHOLD = 0.02  # alert when disagreement_rate > 2%


# --------------------------------------------------------------------------
# Check primitives
# --------------------------------------------------------------------------

def validate_output_schema(result: Any, schema: Mapping[str, Any]) -> List[str]:
    """Cheap structural validation of a task result.

    Supports the small subset used by task runners: required keys, key types,
    and a non-empty constraint. Returns a list of human-readable failures.
    """
    failures: List[str] = []

    required = schema.get("required", ())
    if not isinstance(result, Mapping):
        return ["result is not a mapping"]
    for key in required:
        if key not in result:
            failures.append(f"missing required key: {key!r}")

    for key, expected_type in (schema.get("types") or {}).items():
        if key in result and not isinstance(result[key], expected_type):
            failures.append(
                f"key {key!r} has type {type(result[key]).__name__}, "
                f"expected {expected_type.__name__}"
            )

    for key in schema.get("non_empty", ()):
        value = result.get(key)
        if value is None or (hasattr(value, "__len__") and len(value) == 0):
            failures.append(f"key {key!r} must be non-empty")

    return failures


def check_artifacts(paths: Iterable[str]) -> List[str]:
    """Assert every expected artifact exists and is non-empty."""
    missing: List[str] = []
    for path in paths:
        if not os.path.exists(path):
            missing.append(f"missing artifact: {path}")
        elif os.path.isfile(path) and os.path.getsize(path) == 0:
            missing.append(f"empty artifact: {path}")
    return missing


def check_side_effects(declared: Mapping[str, Any], observed: Mapping[str, Any]) -> List[str]:
    """Assert declared side effects are observable in the observed state."""
    failures: List[str] = []
    for name, expected in declared.items():
        if name not in observed:
            failures.append(f"side effect not observed: {name}")
            continue
        actual = observed[name]
        if callable(expected):
            try:
                ok = bool(expected(actual))
            except Exception as exc:  # a broken assertion is a failure
                failures.append(f"side-effect assertion raised for {name}: {exc}")
                continue
            if not ok:
                failures.append(f"side-effect assertion failed: {name}")
        elif actual != expected:
            failures.append(
                f"side-effect mismatch for {name}: declared {expected!r}, "
                f"observed {actual!r}"
            )
    return failures


# --------------------------------------------------------------------------
# Verification record
# --------------------------------------------------------------------------

@dataclass
class Verification:
    task_id: str
    declared_success: bool
    verified_success: bool
    failures: List[str] = field(default_factory=list)

    @property
    def agreement(self) -> bool:
        return self.declared_success == self.verified_success

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "declared_success": self.declared_success,
            "verified_success": self.verified_success,
            "agreement": self.agreement,
            "failures": list(self.failures),
        }


@dataclass
class TaskSpec:
    task_id: str
    declared_success: bool
    result: Any = None
    schema: Mapping[str, Any] = field(default_factory=dict)
    artifacts: Sequence[str] = ()
    side_effects: Mapping[str, Any] = field(default_factory=dict)
    observed_state: Mapping[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Verifier
# --------------------------------------------------------------------------

class Verifier:
    """Runs post-hoc checks and accumulates agreement statistics."""

    def __init__(self, threshold: float = DISAGREEMENT_THRESHOLD) -> None:
        self.threshold = threshold
        self.records: List[Verification] = []

    def verify(self, spec: TaskSpec) -> Verification:
        failures: List[str] = []

        if spec.schema:
            failures += validate_output_schema(spec.result, spec.schema)
        failures += check_artifacts(spec.artifacts)
        failures += check_side_effects(spec.side_effects, spec.observed_state)

        record = Verification(
            task_id=spec.task_id,
            declared_success=bool(spec.declared_success),
            verified_success=not failures,
            failures=failures,
        )
        self.records.append(record)
        return record

    def verify_all(self, specs: Iterable[TaskSpec]) -> List[Verification]:
        return [self.verify(spec) for spec in specs]

    # -- metrics ---------------------------------------------------------

    def declared_rate(self) -> float:
        if not self.records:
            return 0.0
        return sum(r.declared_success for r in self.records) / len(self.records)

    def verified_rate(self) -> float:
        if not self.records:
            return 0.0
        return sum(r.verified_success for r in self.records) / len(self.records)

    def disagreement_rate(self) -> float:
        if not self.records:
            return 0.0
        return sum(not r.agreement for r in self.records) / len(self.records)

    def report(self) -> Dict[str, Any]:
        rate = self.disagreement_rate()
        return {
            "tasks": len(self.records),
            "declared_success_rate": self.declared_rate(),
            "verified_success_rate": self.verified_rate(),
            "agreement_rate": 1.0 - rate,
            "disagreement_rate": rate,
            "threshold": self.threshold,
            "alert": rate > self.threshold,
            "disagreements": [r.to_dict() for r in self.records if not r.agreement],
        }

    def report_or_alert(self) -> Dict[str, Any]:
        report = self.report()
        if report["alert"]:
            raise DisagreementAlert(
                f"disagreement_rate {report['disagreement_rate']:.4f} "
                f"exceeds threshold {self.threshold:.4f} "
                f"({len(report['disagreements'])} task(s))"
            )
        return report


class DisagreementAlert(RuntimeError):
    """Raised when declared and verified outcomes diverge too often."""


# --------------------------------------------------------------------------
# Convenience
# --------------------------------------------------------------------------

def format_rate(value: float) -> str:
    return f"{value * 100:.1f}%"


def summarize(verifier: Verifier) -> str:
    r = verifier.report()
    lines = [
        f"tasks: {r['tasks']}",
        f"declared_success_rate: {format_rate(r['declared_success_rate'])}",
        f"verified_success_rate: {format_rate(r['verified_success_rate'])}",
        f"disagreement_rate: {format_rate(r['disagreement_rate'])}",
        f"alert: {r['alert']}",
    ]
    for d in r["disagreements"]:
        lines.append(f"  - {d['task_id']}: {'; '.join(d['failures']) or 'no failure detail'}")
    return "\n".join(lines)


def write_report(path: str, verifier: Verifier) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(verifier.report(), fh, indent=2, sort_keys=True)
```