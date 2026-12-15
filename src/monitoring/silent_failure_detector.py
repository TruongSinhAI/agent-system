```python
#!/usr/bin/env python3
"""Silent-failure detector for task-execution metrics.

A 100% success rate over a large task volume (e.g. 501/501 in 7 days) is a
strong signal that the success predicate is lenient rather than that execution
is perfect. This module re-scores already-"completed" tasks against five
non-binary axes and reports a `true_success_rate` that is independent of the
rate the pipeline itself reported.

Axes
----
1. output_nonempty_schema_valid : output exists, is non-empty, and validates
   against the task's declared output schema.
2. deliverable_present          : the artifact the request actually asked for
   (path/URL/file/endpoint) exists and is not a placeholder or stub.
3. no_swallowed_errors          : no unhandled exception, traceback, timeout,
   cancellation, or "retrying after error" marker was absorbed by the runner
   and hidden from the reported status.
4. verification_ran_and_passed  : an independent verification step executed
   and returned a pass (absence of verification counts as a failure here).
5. no_manual_retry_or_correction: no human retry, re-prompt, correction, or
   "that's not what I asked for" follow-up preceded a passing report.

Output
------
`metrics/silent_failures.jsonl`  -- one record per re-scored task
`metrics/silent_failures_summary.json` -- aggregate rates + divergence warning

Exit code is 0 unless `--strict` is passed and the divergence warning fired.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

DEFAULT_OUTPUT_PATH = Path("metrics") / "silent_failures.jsonl"
DEFAULT_SUMMARY_PATH = Path("metrics") / "silent_failures_summary.json"

DIVERGENCE_THRESHOLD = 0.05  # 5%

# --------------------------------------------------------------------------
# Axis 3: swallowed-error signatures
# --------------------------------------------------------------------------

SWALLOWED_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Traceback \(most recent call last\)", re.I),
    re.compile(r"\b(?:raised|threw|unhandled|uncaught)\b.*\b(?:exception|error)\b", re.I),
    re.compile(r"\b(?:timed?\s*out|timeout)\b", re.I),
    re.compile(r"\b(?:deadline exceeded|context deadline|operation timed out)\b", re.I),
    re.compile(r"\b(?:retry|retrying|attempt \d+ of \d+|re-running|retried)\b", re.I),
    re.compile(r"\b(?:cancelled|canceled|SIGKILL|SIGTERM|killed)\b", re.I),
    re.compile(r"\b(?:continue|ignore|pass|suppress)\w*\s+(?:on|after|despite)\s+"
               r"(?:error|exception|failure)", re.I),
    re.compile(r"\b(?:except\s+\w*(?:Exception|BaseException|Error)\s*:\s*pass)\b"),
    re.compile(r"exit(?:ed)?\s+(?:code|status)\s*[=:]\s*(?!0\b)\d+", re.I),
    re.compile(r"\b(?:HTTP\s*)?(?:4\d\d|5\d\d)\s+(?:error|response|status)\b", re.I),
    re.compile(r"\b(?:rate limit|quota exceeded|429|503)\b", re.I),
)

PLACEHOLDER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:TODO|TBD|FIXME|N/?A|coming soon|placeholder|stub)\s*[.!]?\s*$", re.I),
    re.compile(r"<[^>]{0,40}>"),
    re.compile(r"\{\{.*?\}\}"),
    re.compile(r"^\s*(?:\.\.\.|\u2026)\s*$"),
)

CORRECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:that(?:'s| is) not (?:what|right|correct))\b", re.I),
    re.compile(r"\b(?:i asked for|you didn'?t|you did not|you missed|you forgot)\b", re.I),
    re.compile(r"\b(?:retry|redo|try again|re-run|rerun|start over|again please)\b", re.I),
    re.compile(r"\b(?:fix|correct|revise|rework)\s+(?:this|it|that|the)\b", re.I),
    re.compile(r"\b(?:still (?:broken|wrong|failing)|doesn'?t work|does not work)\b", re.I),
    re.compile(r"\b(?:manual(?:ly)?\s+(?:retry|re-rerun|fix|patch|correct))\b", re.I),
)

# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class Axes:
    """Result of the five non-binary re-scoring axes."""

    output_nonempty_schema_valid: bool = False
    deliverable_present: bool = False
    no_swallowed_errors: bool = False
    verification_ran_and_passed: bool = False
    no_manual_retry_or_correction: bool = False
    notes: list[str] = field(default_factory=list)

    AXIS_ORDER = (
        "output_nonempty_schema_valid",
        "deliverable_present",
        "no_swallowed_errors",
        "verification_ran_and_passed",
        "no_manual_retry_or_correction",
    )

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["axes_passed"] = sum(
            1 for name in self.AXIS_ORDER if getattr(self, name)
        )
        d["axes_failed"] = [n for n in self.AXIS_ORDER if not getattr(self, n)]
        return d


@dataclass
class TaskRecord:
    task_id: str
    reported_success: bool
    reported_at: str | None = None
    output: Any = None
    output_schema: dict[str, Any] | None = None
    requested_deliverables: list[str] = field(default_factory=list)
    artifacts_root: str | None = None
    logs: list[str] = field(default_factory=list)
    verification: dict[str, Any] | None = None
    conversation: list[dict[str, Any]] = field(default_factory=list)
    attempts: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def attempt_count(self) -> int:
        if self.attempts is not None:
            return int(self.attempts)
        return 1 + sum(
            1
            for turn in self.conversation
            if str(turn.get("role", "")).lower() in {"user", "human", "operator"}
            and _matches_any(turn.get("content", ""), CORRECTION_PATTERNS)
        )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _matches_any(text: Any, patterns: Iterable[re.Pattern[str]]) -> bool:
    if not text:
        return False
    blob = text if isinstance(text, str) else json.dumps(text, default=str)
    return any(p.search(blob) for p in patterns)


def