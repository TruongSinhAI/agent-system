```python
"""SilentFailureDetector

Hourly scheduled job that audits the 100% success rate for false positives.

Conditions checked
------------------
1. swallowed_failures : executor reported success but output was empty/truncated
                        or a tool returned an error string that was swallowed.
2. slow_but_green     : task duration exceeded the p95 duration threshold.
3. retried_yet_green  : task retried internally yet still reported success.
4. uninstrumented     : any 7-day window with zero failures AND zero logged
                        tool errors -> success counter is potentially
                        uninstrumented.

Findings are emitted to ``reports/health_YYYY-MM-DD.json``.  A WARN-level
alert is raised when condition (4) holds for 3 consecutive days.
"""

from __future__ import annotations

import json
import logging
import os
import statistics
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Deque, Dict, Iterable, List, Optional, Sequence

LOGGER = logging.getLogger("health.silent_failure_detector")

REPORT_DIR = os.environ.get("HEALTH_REPORT_DIR", "reports")
P95_MULTIPLIER = 1.0          # threshold == measured p95 of the trailing window
UNINSTRUMENTED_WINDOW_DAYS = 7
CONSECUTIVE_WARN_DAYS = 3

# Error strings that tools are known to return; if one appears in a task that
# is nevertheless marked successful, the error was swallowed.
SWALLOWED_ERROR_MARKERS: Sequence[str] = (
    "Traceback (most recent call last)",
    "ERROR",
    "Error:",
    "error:",
    "Exception:",
    "exit code 1",
    "exit status 1",
    "non-zero exit",
    "command not found",
    "Permission denied",
    "Traceback",
    "FAILED",
    "returned no output",
)


@dataclass
class TaskRecord:
    task_id: str
    started_at: datetime
    finished_at: Optional[datetime]
    success: bool
    output: str = ""
    truncated: bool = False
    tool_errors: List[str] = field(default_factory=list)
    internal_retries: int = 0

    @property
    def duration_seconds(self) -> Optional[float]:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()


@dataclass
class Finding:
    condition: str
    task_id: Optional[str]
    detail: str
    severity: str = "WARN"

    def as_dict(self) -> Dict[str, object]:
        return {
            "condition": self.condition,
            "task_id": self.task_id,
            "detail": self.detail,
            "severity": self.severity,
        }


class SilentFailureDetector:
    """Audits the success counter for false positives."""

    def __init__(
        self,
        task_source,
        tool_error_source=None,
        report_dir: str = REPORT_DIR,
        p95_multiplier: float = P95_MULTIPLIER,
    ) -> None:
        self.task_source = task_source
        self.tool_error_source = tool_error_source or (lambda _since: [])
        self.report_dir = report_dir
        self.p95_multiplier = p95_multiplier
        # Trailing per-day flags for condition (4).
        self._uninstrumented_days: Deque[date] = deque(maxlen=CONSECUTIVE_WARN_DAYS)
        self._last_run: Optional[datetime] = None

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------
    def run(self, now: Optional[datetime] = None) -> Dict[str, object]:
        """Hourly entry point.  Safe to call unconditionally."""
        now = now or datetime.now(timezone.utc)
        self._last_run = now
        findings: List[Finding] = []

        window_start = now - timedelta(days=UNINSTRUMENTED_WINDOW_DAYS)
        tasks = list(self.task_source(window_start, now))

        findings.extend(self._check_swallowed_failures(tasks))
        findings.extend(self._check_slow_but_green(tasks))
        findings.extend(self._check_retried_yet_green(tasks))
        findings.extend(self._check_uninstrumented(tasks, window_start, now))

        payload = {
            "generated_at": now.isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": now.isoformat(),
            "tasks_audited": len(tasks),
            "findings": [f.as_dict() for f in findings],
            "uninstrumented_consecutive_days": len(self._uninstrumented_days),
        }
        path = self._write_report(now)
        payload["report_path"] = path
        LOGGER.info("silent-failure audit complete: %d finding(s) -> %s", len(findings), path)
        return payload

    # ------------------------------------------------------------------
    # Condition 1: reported success, but output empty/truncated or error swallowed
    # ------------------------------------------------------------------
    def _check_swallowed_failures(self, tasks: Iterable[TaskRecord]) -> List[Finding]:
        findings: List[Finding] = []
        for task in tasks:
            if not task.success:
                continue
            if not task.output.strip():
                findings.append(
                    Finding(
                        "swallowed_failure",
                        task.task_id,
                        "executor reported success but output was empty",
                    )
                )
            elif task.truncated:
                findings.append(
                    Finding(
                        "swallowed_failure",
                        task.task_id,
                        "executor reported success but output was truncated",
                    )
                )
            for err in task.tool_errors:
                if any(marker in err for marker in SWALLOWED_ERROR_MARKERS):
                    findings.append(
                        Finding(
                            "swallowed_failure",
                            task.task_id,
                            f"tool error string swallowed by successful task: {err[:200]}",
                        )
                    )
        return findings

    # ------------------------------------------------------------------
    # Condition 2: slow-but-green (duration over p95)
    # ------------------------------------------------------------------
    def _check_slow_but_green(self, tasks: Sequence[TaskRecord]) -> List[Finding]:
        durations = [t.duration_seconds for t in tasks if t.duration_seconds is not None]
        if len(durations) < 2:
            return []
        threshold = statistics.quantiles(durations, n=20)[18] * self.p95_multiplier  # p95
        findings: List[Finding] = []
        for task in tasks:
            dur = task.duration_seconds
            if dur is None:
                continue
            if dur > threshold and task.success:
                findings.append(
                    Finding(
                        "slow_but_green",
                        task.task_id,
                        f"duration {dur:.1f}s exceeds p95 threshold {threshold:.1f}s "
                        "yet reported success",
                    )
                )
        return findings

    # ------------------------------------------------------------------
    # Condition 3: retried internally yet still reported success
    # ------------------------------------------------------------------
    def _check_retried_yet_green(self, tasks: Iterable[TaskRecord]) -> List[Finding]:
        return [
            Finding(
                "retried_yet_green",
                task.task_id,
                f"task retried internally {task.internal_retries} time(s) "
                "and still reported success",
            )
            for task in tasks
            if task.success and task.internal_retries > 0
        ]

    # ------------------------------------------------------------------
    # Condition 4: 7-day window with zero failures AND zero tool errors
    # ------------------------------------------------------------------
    def _check_uninstrumented(
        self,
        tasks: Sequence[TaskRecord],
        window_start: datetime,
        now: datetime,
    ) -> List[Finding]:
        failures = [t for t in tasks if not t.success]
        tool_errors = list(self.tool_error_source(window_start, now))
        if failures or tool_errors:
            # Reset the consecutive-day streak.
            self._uninstrumented_days.clear()
            return []

        today = now.date()
        if not self._uninstrumented_days or self._uninstrumented_days[-1] != today - timedelta(days=1):
            self._uninstrumented_days.clear()
        self._uninstrumented_days.append(today)

        findings = [
            Finding(
                "uninstrumented",
                None,
                f"{UNINSTRUMENTED_WINDOW_DAYS}-day window "
                f"{window_start.date()}..{now.date()} has