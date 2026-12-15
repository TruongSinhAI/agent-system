```python
"""Task runner with soft-failure instrumentation.

Soft failures are recorded but never flip the success flag. Each signal is
appended to `metrics/soft_signals.jsonl` and aggregated into the daily summary
as `soft_failure_rate` alongside `success_rate`.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
SOFT_SIGNALS_PATH = METRICS_DIR / "soft_signals.jsonl"
DAILY_SUMMARY_PATH = METRICS_DIR / "daily_summary.json"

# A run whose elapsed time reaches this fraction of its budget counts as a
# soft timeout signal (it still succeeded, but barely).
TIMEOUT_BUDGET_FRACTION = 0.80

SOFT_SIGNAL_TYPES = (
    "retry",                 # retry_count > 0
    "fallback",              # fallback path taken
    "timeout_near_budget",   # elapsed >= 80% of time budget
    "output_truncated",      # output clipped at a length cap
    "schema_coerced",        # output repaired to fit the expected schema
    "empty_result",          # success with an empty payload
    "low_confidence",        # success below the confidence threshold
    "human_correction",      # human edited the result after completion
)


@dataclass
class SoftSignal:
    signal: str
    task: str
    run_id: str
    detail: dict = field(default_factory=dict)

    def to_record(self) -> dict:
        return {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "run_id": self.run_id,
            "task": self.task,
            "signal": self.signal,
            "success": True,  # soft by definition: never flips the flag
            **self.detail,
        }


class SoftSignalRecorder:
    """Appends soft-failure signals to a JSONL file."""

    def __init__(self, path: Path = SOFT_SIGNALS_PATH) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, signal: SoftSignal) -> None:
        if signal.signal not in SOFT_SIGNAL_TYPES:
            raise ValueError(f"unknown soft signal: {signal.signal}")
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(signal.to_record(), sort_keys=True) + "\n")


@dataclass
class TaskResult:
    success: bool
    output: Any = None
    confidence: float = 1.0
    retries: int = 0
    used_fallback: bool = False
    elapsed: float = 0.0
    budget: float = 0.0
    truncated: bool = False
    coerced: bool = False


class InstrumentedTaskRunner:
    def __init__(
        self,
        fn: Callable[..., Any],
        *,
        budget: float = 30.0,
        max_retries: int = 3,
        confidence_floor: float = 0.6,
        output_cap: int = 4096,
        recorder: Optional[SoftSignalRecorder] = None,
    ) -> None:
        self.fn = fn
        self.budget = budget
        self.max_retries = max_retries
        self.confidence_floor = confidence_floor
        self.output_cap = output_cap
        self.recorder = recorder or SoftSignalRecorder()

    # ---- signal helpers -------------------------------------------------

    def _emit(self, task: str, run_id: str, signal: str, **detail: Any) -> None:
        self.recorder.emit(SoftSignal(signal, task, run_id, detail))

    def _inspect(self, task: str, run_id: str, res: TaskResult) -> None:
        if res.retries > 0:
            self._emit(task, run_id, "retry", retry_count=res.retries)
        if res.used_fallback:
            self._emit(task, run_id, "fallback")
        if res.budget > 0 and res.elapsed >= TIMEOUT_BUDGET_FRACTION * res.budget:
            self._emit(
                task,
                run_id,
                "timeout_near_budget",
                elapsed=round(res.elapsed, 4),
                budget=res.budget,
                fraction=round(res.elapsed / res.budget, 4),
            )
        if res.truncated:
            self._emit(task, run_id, "output_truncated")
        if res.coerced:
            self._emit(task, run_id, "schema_coerced")
        if res.success and not res.output:
            self._emit(task, run_id, "empty_result")
        if res.success and res.confidence < self.confidence_floor:
            self._emit(
                task,
                run_id,
                "low_confidence",
                confidence=res.confidence,
                floor=self.confidence_floor,
            )

    # ---- execution ------------------------------------------------------

    def run(self, task: str, *args: Any, **kwargs: Any) -> TaskResult:
        run_id = uuid.uuid4().hex
        started = time.monotonic()
        res: TaskResult = self.fn(*args, **kwargs) if callable(self.fn) else TaskResult(True)
        if res.budget <= 0:
            res.budget = self.budget
        res.elapsed = time.monotonic() - started
        self._inspect(task, run_id, res)
        res.run_id = run_id  # type: ignore[attr-defined]
        return res

    def record_human_correction(self, task: str, run_id: str, note: str = "") -> None:
        """Call after a human edits a completed result."""
        self._emit(task, run_id, "human_correction", note=note)


def soft_failure_rate(day: Optional[str] = None) -> float:
    """Share of runs on `day` that carried at least one soft signal."""
    day = day or datetime.now(timezone.utc).date().isoformat()
    runs: set[str] = set()
    flagged: set[str] = set()
    if not SOFT_SIGNALS_PATH.exists():
        return 0.0
    with SOFT_SIGNALS_PATH.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if not rec.get("ts", "").startswith(day):
                continue
            run_id = rec["run_id"]
            runs.add(run_id)
            flagged.add(run_id)
    return round(len(flagged) / len(runs), 4) if runs else 0.0


def write_daily_summary(
    total_runs: int,
    successful_runs: int,
    day: Optional[str] = None,
) -> dict:
    """Daily summary: success_rate plus the new soft_failure_rate field."""
    day = day or datetime.now(timezone.utc).date().isoformat()
    summary = {
        "day": day,
        "total_runs": total_runs,
        "successful_runs": successful_runs,
        "success_rate": round(successful_runs / total_runs, 4) if total_runs else 0.0,
        "soft_failure_rate": soft_failure_rate(day),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    DAILY_SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    DAILY_SUMMARY_PATH.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary
```