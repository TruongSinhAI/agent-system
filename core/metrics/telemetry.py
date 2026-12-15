```python
"""core/metrics/telemetry.py

Telemetry recorder for task execution.

Writes one JSON line per task to ``data/metrics/tasks.jsonl`` with the fields:

    ts, task_id, task_signature, status, duration_ms,
    p50_latency_ms, p95_latency_ms, tokens_in, tokens_out,
    cost_usd, retry_count, tool_calls, cache_hit

Rolling p50/p95 latencies are maintained in-process over a bounded window and
are emitted alongside each record so that a single tail of the file is enough
to reconstruct SLO behaviour over time.

The recorder also performs the SLO evaluation via ``core.metrics.slo.check``
and logs a ``degraded`` flag on the emitted record. The flag is purely
observational: it never alters the task's success verdict.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional

try:  # companion module
    from core.metrics.slo import SLO, check as _slo_check
except Exception:  # pragma: no cover - fallback when module is unavailable
    SLO = None  # type: ignore[assignment]

    def _slo_check(task: Any) -> Dict[str, Any]:  # type: ignore[no-redef]
        return {"degraded": False, "reasons": []}


DEFAULT_METRICS_PATH = Path("data/metrics/tasks.jsonl")
DEFAULT_WINDOW = 1000

RECORD_FIELDS: List[str] = [
    "ts",
    "task_id",
    "task_signature",
    "status",
    "duration_ms",
    "p50_latency_ms",
    "p95_latency_ms",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "retry_count",
    "tool_calls",
    "cache_hit",
    "degraded",
    "slo_reasons",
]


@dataclass
class TaskRecord:
    """Raw inputs for a single task telemetry record."""

    task_id: str
    task_signature: str
    status: str
    duration_ms: float
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    retry_count: int = 0
    tool_calls: int = 0
    cache_hit: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)


class _RollingLatency:
    """Bounded window percentile tracker for task latency."""

    __slots__ = ("_window", "_samples")

    def __init__(self, window: int = DEFAULT_WINDOW) -> None:
        self._window = max(1, int(window))
        self._samples: Deque[float] = deque(maxlen=self._window)

    def add(self, duration_ms: float) -> None:
        self._samples.append(float(duration_ms))

    def percentile(self, pct: float) -> Optional[float]:
        if not self._samples:
            return None
        ordered = sorted(self._samples)
        if len(ordered) == 1:
            return round(ordered[0], 3)
        rank = (len(ordered) - 1) * (pct / 100.0)
        low = int(rank)
        high = min(low + 1, len(ordered) - 1)
        frac = rank - low
        value = ordered[low] * (1.0 - frac) + ordered[high] * frac
        return round(value, 3)

    def p50(self) -> Optional[float]:
        return self.percentile(50.0)

    def p95(self) -> Optional[float]:
        return self.percentile(95.0)

    def __len__(self) -> int:
        return len(self._samples)


class Telemetry:
    """Append-only JSONL recorder for per-task metrics."""

    def __init__(
        self,
        path: os.PathLike | str = DEFAULT_METRICS_PATH,
        window: int = DEFAULT_WINDOW,
        slo: Any = None,
        flush: bool = True,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._latency = _RollingLatency(window)
        self._slo = slo if slo is not None else SLO
        self._flush = flush
        self._fh = None

    # ------------------------------------------------------------------ #
    # record
    # ------------------------------------------------------------------ #
    def record(self, rec: TaskRecord) -> Dict[str, Any]:
        """Write one JSON line for a completed task and return the record."""
        self._latency.add(rec.duration_ms)

        slo_result = self._evaluate(rec)
        degraded = bool(slo_result.get("degraded", False))
        reasons: List[str] = list(slo_result.get("reasons", []) or [])

        line = {
            "ts": time.time(),
            "task_id": rec.task_id,
            "task_signature": rec.task_signature,
            "status": rec.status,
            "duration_ms": round(float(rec.duration_ms), 3),
            "p50_latency_ms": self._latency.p50(),
            "p95_latency_ms": self._latency.p95(),
            "tokens_in": int(rec.tokens_in),
            "tokens_out": int(rec.tokens_out),
            "cost_usd": round(float(rec.cost_usd), 6),
            "retry_count": int(rec.retry_count),
            "tool