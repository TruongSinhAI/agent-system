"""Near-miss / synthetic-failure capture.

Adds a capture path alongside the existing hard-failure logger: tasks that
*completed* but blew past a duration or token threshold (p95) or that needed a
retry are recorded as ``soft failure`` records using the exact same schema as
hard failures, then emitted to the ``near_misses`` queue for ``kb_ingest.py``
to turn into ``pitfall`` knowledge entries tagged ``type: anti_pattern``.
"""

from __future__ import annotations

import json
import statistics
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal, Mapping, Sequence

NEAR_MISSES_QUEUE = "near_misses"
HARD_FAILURES_QUEUE = "hard_failures"

# Same schema as hard failures; only `severity` and `outcome` differ.
RECORD_SCHEMA_VERSION = "1.2"

DEFAULT_P95_QUANTILE = 0.95
DEFAULT_HISTORY_WINDOW = 500


@dataclass(frozen=True)
class Thresholds:
    """p95-style cutoffs used to decide whether a success is a near miss."""

    duration_s: float
    tokens: int

    @classmethod
    def from_history(
        cls,
        durations: Sequence[float],
        tokens: Sequence[int],
        quantile: float = DEFAULT_P95_QUANTILE,
    ) -> "Thresholds":
        return cls(
            duration_s=_quantile(durations, quantile),
            tokens=int(_quantile(tokens, quantile)),
        )


@dataclass
class NearMissRecord:
    task_id: str
    outcome: Literal["soft_failure"]
    severity: Literal["soft"]
    schema_version: str = RECORD_SCHEMA_VERSION
    ts: float = field(default_factory=time.time)
    task: str = ""
    duration_s: float = 0.0
    tokens: int = 0
    retries: int = 0
    reasons: list[str] = field(default_factory=list)
    thresholds: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    context: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "task": self.task,
            "outcome": self.outcome,
            "severity": self.severity,
            "ts": self.ts,
            "duration_s": self.duration_s,
            "tokens": self.tokens,
            "retries": self.retries,
            "reasons": list(self.reasons),
            "thresholds": dict(self.thresholds),
            "error": self.error,
            "context": dict(self.context),
        }


class NearMissCapture:
    """Evaluates completed tasks and pushes near misses onto a queue."""

    def __init__(
        self,
        queue: list[dict[str, Any]] | None = None,
        *,
        thresholds: Thresholds | None = None,
        quantile: float = DEFAULT_P95_QUANTILE,
        history_window: int = DEFAULT_HISTORY_WINDOW,
    ) -> None:
        self.queue: list[dict[str, Any]] = queue if queue is not None else []
        self.quantile = quantile
        self.history_window = history_window
        self._durations: list[float] = []
        self._tokens: list[int] = []
        self._thresholds = thresholds

    @property
    def thresholds(self) -> Thresholds | None:
        return self._thresholds

    def observe(self, duration_s: float, tokens: int) -> None:
        """Feed a completed task into the p95 estimator."""
        self._durations.append(duration_s)
        self._tokens.append(tokens)
        if len(self._durations) > self.history_window:
            del self._durations[: len(self._durations) - self.history_window]
        if len(self._tokens) > self.history_window:
            del self._tokens[: len(self._tokens) - self.history_window]
        self._thresholds = None

    def set_thresholds(self, thresholds: Thresholds) -> None:
        self._thresholds = thresholds

    def _active_thresholds(self) -> Thresholds:
        if self._thresholds is not None:
            return self._thresholds
        if self._durations and self._tokens:
            return Thresholds.from_history(
                self._durations, self._tokens, self.quantile
            )
        return Thresholds(duration_s=float("inf"), tokens=10**9)

    def capture(
        self,
        *,
        task: str,
        task_id: str | None = None,
        duration_s: float,
        tokens: int,
        retries: int = 0,
        succeeded: bool = True,
        error: str | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> NearMissRecord | None:
        """Record a near miss if the task tripped a threshold or needed a retry."""
        thresholds = self._active_thresholds()
        reasons: list[str] = []
        if duration_s > thresholds.duration_s:
            reasons.append("duration_over_p95")
        if tokens > thresholds.tokens:
            reasons.append("tokens_over_p95")
        if retries > 0:
            reasons.append("retried")

        if not succeeded:
            return None  # hard failures keep their existing path
        if not reasons:
            return None

        record = NearMissRecord(
            task_id=task_id or uuid.uuid4().hex,
            outcome="soft_failure",
            severity="soft",
            task=task,
            duration_s=duration_s,
            tokens=tokens,
            retries=retries,
            reasons=reasons,
            thresholds={
                "duration_s": thresholds.duration_s,
                "tokens": thresholds.tokens,
                "quantile": self.quantile,
            },
            error=error,
            context=dict(context or {}),
        )
        self.queue.append(record.as_dict())
        return record

    def drain(self) -> list[dict[str, Any]]:
        drained, self.queue = self.queue, []
        return drained


def near_miss_to_pitfall(record: Mapping[str, Any]) -> dict[str, Any]:
    """kb_ingest.py entry point: soft failure -> pitfall / anti_pattern entry."""
    reasons = list(record.get("reasons", []))
    return {
        "kind": "pitfall",
        "type": "anti_pattern",
        "id": f"pitfall:{record.get('task_id', uuid.uuid4().hex)}",
        "title": f"Near miss: {record.get('task', 'unknown task')}",
        "body": _pitfall_body(record, reasons),
        "tags": ["anti_pattern", "near_miss", *reasons],
        "source": {
            "queue": NEAR_MISSES_QUEUE,
            "task_id": record.get("task_id"),
            "ts": record.get("ts"),
        },
        "metrics": {
            "duration_s": record.get("duration_s"),
            "tokens": record.get("tokens"),
            "retries": record.get("retries"),
            "thresholds": record.get("thresholds"),
        },
    }


def ingest_near_misses(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [near_miss_to_pitfall(r) for r in records]