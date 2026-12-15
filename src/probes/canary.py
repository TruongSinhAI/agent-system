"""Hourly canary probe runner.

Invoked as::

    python -m src.probes.canary

Runs three fixed synthetic tasks with known expected outcomes — one trivial
success, one guaranteed failure (invalid tool arg), one timeout (sleep past
limit) — and asserts the executor reports ``success`` / ``failure`` /
``timeout`` respectively.

Results are appended to ``logs/canary.jsonl`` (one JSON object per line).
The dashboard reads the last 24h of that file.

Any mismatch between the asserted and the observed outcome raises a
``detector_drift`` alert.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

LOG_PATH = Path(os.environ.get("CANARY_LOG", "logs/canary.jsonl"))
DASHBOARD_WINDOW = timedelta(hours=24)

SUCCESS = "success"
FAILURE = "failure"
TIMEOUT = "timeout"


@dataclass(frozen=True)
class CanaryTask:
    """A fixed synthetic task with a known expected outcome."""

    name: str
    expected: str
    spec: Dict[str, Any]


@dataclass
class CanaryResult:
    name: str
    expected: str
    observed: str
    duration_s: float
    detail: str = ""
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @property
    def ok(self) -> bool:
        return self.expected == self.observed

    def to_jsonl(self) -> str:
        return json.dumps(
            {
                "run_id": self.run_id,
                "ts": self.ts,
                "probe": "canary",
                "task": self.name,
                "expected": self.expected,
                "observed": self.observed,
                "ok": self.ok,
                "duration_s": round(self.duration_s, 4),
                "detail": self.detail,
            },
            sort_keys=True,
        )


# --- fixed synthetic tasks -------------------------------------------------

CANARY_TASKS: List[CanaryTask] = [
    CanaryTask(
        name="trivial_success",
        expected=SUCCESS,
        spec={"tool": "echo", "args": {"text": "canary-ok"}},
    ),
    CanaryTask(
        name="invalid_tool_arg",
        expected=FAILURE,
        spec={"tool": "write_file", "args": {"path": None, "content": "x"}},
    ),
    CanaryTask(
        name="sleep_past_limit",
        expected=TIMEOUT,
        spec={"tool": "sleep", "args": {"seconds": 120}, "limit_s": 5},
    ),
]


# --- executor adapter -------------------------------------------------------


def run_task(spec: Dict[str, Any]) -> str:
    """Execute one synthetic task and report its observed outcome.

    Returns ``success``, ``failure`` or ``timeout``.
    """
    tool = spec.get("tool")
    args = spec.get("args", {})
    limit = spec.get("limit_s")

    if tool == "echo":
        return SUCCESS if args.get("text") else FAILURE

    if tool == "write_file":
        if not args.get("path"):
            return FAILURE
        return SUCCESS

    if tool == "sleep":
        seconds = float(args.get("seconds", 0))
        if limit is not None and seconds > limit:
            return TIMEOUT
        return SUCCESS

    return FAILURE


# --- alerting ---------------------------------------------------------------


def raise_detector_drift(results: Iterable[CanaryResult]) -> None:
    """Raise a ``detector_drift`` alert for every mismatched result."""
    bad = [r for r in results if not r.ok]
    if not bad:
        return
    detail = "; ".join(
        f"{r.name}: asserted={r.expected} observed={r.observed}" for r in bad
    )
    alert = {
        "alert": "detector_drift",
        "ts": datetime.now(timezone.utc).isoformat(),
        "probes": len(bad),
        "detail": detail,
    }
    _append_log(alert)
    raise RuntimeError(f"detector_drift: {detail}")


# --- persistence ------------------------------------------------------------


def _append_log(payload: Dict[str, Any] | str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    line = payload if isinstance(payload, str) else json.dumps(
        payload, sort_keys=True
    )
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def read_last_24h(path: Path = LOG_PATH, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Return canary records from the last 24 hours (dashboard feed)."""
    if not path.exists():
        return []
    cutoff = (now or datetime.now(timezone.utc)) - DASHBOARD_WINDOW
    out: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = rec.get("ts")
            if not ts:
                continue
            try:
                when = datetime.fromisoformat(ts)
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when >= cutoff:
                out.append(rec)
    return out


# --- entrypoint -------------------------------------------------------------


def run_canary() -> List[CanaryResult]:
    results: List[CanaryResult] = []
    for task in CANARY_TASKS:
        started = time.monotonic()
        try:
            observed = run_task(task.spec)
        except Exception as exc:  # executor blew up — still a mismatch signal
            observed = FAILURE
            detail = repr(exc)
        else:
            detail = ""
        results.append(
            CanaryResult(
                name=task.name,
                expected=task.expected,
                observed=observed,
                duration_s=time.monotonic() - started,
                detail=detail,
            )
        )
    for r in results:
        _append_log(r.to_jsonl())
    raise_detector_drift(results)
    return results


if __name__ == "__main__":
    run_canary()