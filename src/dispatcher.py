"""Task instrumentation: structured timing spans, run ledger, and metric aggregation.

Emitted per task execution:
    started_at, ended_at, duration_ms, tool_calls[], retry_count,
    self_reported_confidence (0-1, emitted by the agent), status, error.

Spans are appended to runs.jsonl and aggregated into p50/p95 duration and
confidence metrics consumed by the dashboard and by the silent-failure rules.
"""

from __future__ import annotations

import json
import math
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

RUNS_PATH = Path(os.environ.get("RUNS_JSONL", "runs.jsonl"))
CONFIDENCE_MIN = 0.0
CONFIDENCE_MAX = 1.0

# Silent-failure thresholds (tunable per deployment).
SILENT_FAILURE_MAX_DURATION_MS = 50
SILENT_FAILURE_MIN_TOOL_CALLS = 1
SILENT_FAILURE_MAX_CONFIDENCE = 0.35
SILENT_FAILURE_MAX_RETRIES = 0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


@dataclass
class ToolCall:
    name: str
    started_at: str
    ended_at: str | None = None
    duration_ms: int | None = None
    ok: bool = True
    args_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "ok": self.ok,
            "args_digest": self.args_digest,
        }


@dataclass
class TaskSpan:
    """One instrumented task execution."""

    task_id: str
    task_name: str
    started_at: str
    ended_at: str | None = None
    duration_ms: int | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    retry_count: int = 0
    self_reported_confidence: float | None = None
    status: str = "running"
    error: str | None = None
    _t0: float = field(default_factory=time.perf_counter, repr=False)

    def record_tool_call(self, call: ToolCall) -> None:
        self.tool_calls.append(call)

    def note_retry(self) -> None:
        self.retry_count += 1

    def set_confidence(self, value: float) -> None:
        if not (CONFIDENCE_MIN <= value <= CONFIDENCE_MAX):
            raise ValueError(
                f"self_reported_confidence must be in [0,1], got {value!r}"
            )
        self.self_reported_confidence = value

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_name": self.task_name,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "tool_calls": [c.to_dict() for c in self.tool_calls],
            "retry_count": self.retry_count,
            "self_reported_confidence": self.self_reported_confidence,
            "status": self.status,
            "error": self.error,
        }


class RunLedger:
    """Append-only writer for runs.jsonl."""

    def __init__(self, path: Path | str = RUNS_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, span: TaskSpan) -> None:
        line = json.dumps(span.to_dict(), sort_keys=True, separators=(",", ":"))
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def read(self) -> Iterator[dict[str, Any]]:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    yield json.loads(raw)
                except json.JSONDecodeError:
                    continue


def instrument_task(
    task_id: str,
    task_name: str,
    ledger: RunLedger | None = None,
) -> "TaskInstrumentor":
    return TaskInstrumentor(task_id, task_name, ledger or RunLedger())


class TaskInstrumentor:
    """Context manager that opens a span, closes it, and writes it to runs.jsonl."""

    def __init__(self, task_id: str, task_name: str, ledger: RunLedger) -> None:
        self.span = TaskSpan(task_id=task_id, task_name=task_name, started_at=_iso(_utcnow()))
        self.ledger = ledger

    def __enter__(self) -> TaskSpan:
        return self.span

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.span.ended_at = _iso(_utcnow())
        self.span.duration_ms = int((time.perf_counter() - self.span._t0) * 1000)
        if exc_type is not None:
            self.span.status = "error"
            self.span.error = f"{exc_type.__name__}: {exc}"
        elif self.span.status == "running":
            self.span.status = "complete"
        if self.span.self_reported_confidence is None:
            # Agent is required to emit this; record absence explicitly so the
            # silent-failure rules can flag it rather than silently defaulting.
            self.span.status = "incomplete"
        self.ledger.append(self.span)
        return False

    # Convenience helpers used by the agent loop.
    def tool_call(self, name: str, **kwargs: Any) -> "_ToolCallSpan":
        return _ToolCallSpan(self.span, name, **kwargs)

    def retry(self) -> None:
        self.span.note_retry()

    def confidence(self, value: float) -> None:
        self.span.set_confidence(value)


class _ToolCallSpan:
    def __init__(self, span: TaskSpan, name: str, **kwargs: Any) -> None:
        self._span = span
        self._call = ToolCall(name=name, started_at=_iso(_utcnow()))

    def __enter__(self) -> ToolCall:
        return self._call

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._call.ended_at = _iso(_utcnow())
        self._call.duration_ms = int(
            (datetime.fromisoformat(self._call.ended_at)
             - datetime.fromisoformat(self._call.started_at)).total_seconds() * 1000
        )
        self._call.ok = exc_type is None
        self._span.record_tool_call(self._call)
        return False


# ---------------------------------------------------------------------------
# Aggregation: p50/p95 duration and confidence for the dashboard.
# ---------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Linear-interpolated percentile; None for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[lo])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


def aggregate(ledger: RunLedger | None = None) -> dict[str,