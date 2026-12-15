```python
"""agentctl.quality — post-run assertion layer.

Runs after *every* task (success or failure) and emits an independent
`quality_score` in [0, 1] that is deliberately decoupled from the binary
`status` flag.

Checks
------
1. output_non_empty        — did the task actually produce a payload?
2. schema_conformance      — does the payload satisfy the task's declared
                             output schema?
3. tool_call_completion    — did every tool call the plan requested return?
4. retry_count_zero        — did the task complete without a retry?

Persistence
-----------
Every evaluation is appended to `metrics/quality_events.jsonl` (one JSON
object per line, atomic append, never rewritten).

CLI
---
    agentctl quality report --window 7d [--json] [--out metrics/quality_report.json]

Threshold rule
--------------
    quality_score < 0.6  =>  task verdict `degraded`, even when
                             status == "success".
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

QUALITY_EVENTS_PATH = Path(
    os.environ.get("AGENTCTL_QUALITY_EVENTS", "metrics/quality_events.jsonl")
)

#: Below this score a task is marked `degraded` regardless of `status`.
DEGRADED_THRESHOLD = float(os.environ.get("AGENTCTL_DEGRADED_THRESHOLD", "0.6"))

#: Weights must sum to 1.0. Each check contributes a *partial* credit in
#: [0, 1] so that e.g. 8/10 tool calls returning scores 0.8 on that axis.
CHECK_WEIGHTS: Dict[str, float] = {
    "output_non_empty": 0.15,
    "schema_conformance": 0.35,
    "tool_call_completion": 0.35,
    "retry_count_zero": 0.15,
}

EVENT_SCHEMA_VERSION = "1.0"

VERDICT_CLEAN = "clean"
VERDICT_DEGRADED = "degraded"
VERDICT_FAILED = "failed"

__all__ = [
    "CheckResult",
    "QualityScore",
    "QualityEvaluator",
    "score_task_run",
    "record_quality_event",
    "apply_post_run_assertions",
    "load_quality_events",
    "build_quality_report",
    "register_quality_cli",
]


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class CheckResult:
    """Outcome of a single quality assertion."""

    name: str
    passed: bool
    #: Partial credit in [0, 1]; 0.0 == total failure, 1.0 == perfect.
    credit: float = 1.0
    #: Machine-readable reason code, e.g. "empty_payload".
    reason: str = "ok"
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def weight(self) -> float:
        return CHECK_WEIGHTS.get(self.name, 0.0)

    @property
    def weighted_credit(self) -> float:
        return max(0.0, min(1.0, self.credit)) * self.weight

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["weight"] = self.weight
        d["weighted_credit"] = round(self.weighted_credit, 6)
        return d


@dataclass
class QualityScore:
    """Aggregate result of the post-run assertion layer."""

    task_id: str
    run_id: str
    quality_score: float
    verdict: str
    status: str
    checks: Dict[str, CheckResult]
    degraded: bool
    threshold: float = DEGRADED_THRESHOLD
    metrics: Dict[str, Any] = field(default_factory=dict)
    ts: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @property
    def failed_checks(self) -> List[str]:
        return sorted(n for n, c in self.checks.items() if not c.passed)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": EVENT_SCHEMA_VERSION,
            "ts": self.ts,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "status": self.status,
            "quality_score": round(self.quality_score, 6),
            "verdict": self.verdict,
            "degraded": self.degraded,
            "threshold": self.threshold,
            "checks": {n: c.to_dict() for n, c in sorted(self.checks.items())},
            "failed_checks": self.failed_checks,
            "metrics": self.metrics,
        }


# --------------------------------------------------------------------------- #
# Check implementations
# --------------------------------------------------------------------------- #


def _is_empty(value: Any) -> bool:
    """Semantic emptiness test used by `output_non_empty`."""
    if value is None:
        return True
    if isinstance(value, (str, bytes, bytearray)):
        return len(value.strip()) == 0
    if isinstance(value, Mapping):
        return len(value) == 0
    if isinstance(value, (list, tuple, set)):
        return len(value) == 0
    return False


def check_output_non_empty(task_run: Mapping[str, Any]) -> CheckResult:
    """(1) The task must have produced a non-empty output payload."""
    output = task_run.get("output")
    if _is_empty(output):
        return CheckResult(
            name="output_non_empty",
            passed=False,
            credit=0.0,
            reason="empty_payload",
            detail={"output_type": type(output).__name__},
        )

    # Partial credit: penalise payloads that are technically non-empty but
    # carry essentially no information (e.g. {"result": null}, {"items": []}).
    total, informative = _payload_breadth(output)
    if total == 0:
        return CheckResult(
            name="output_non_empty",
            passed=False,
            credit=0.0,
            reason="payload_carries_no_data",
        )

    ratio = informative / total
    if ratio < 0.5:
        return CheckResult(
            name="output_non_empty",
            passed=False,
            credit=round(ratio, 6),
            reason="payload_mostly