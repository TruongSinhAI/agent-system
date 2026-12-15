```python
# src/metrics/tracker.py
"""Performance-distribution tracker.

Binary success rate saturated at 100% and no longer discriminates between
runs, so every task is instrumented with a continuous performance profile:

    duration_ms, token_in, token_out, retry_count, tool_call_count

Events are appended to `metrics/events.jsonl` (one JSON object per line) and
are the sole input to `src/metrics/report.py` and the `perf_trends` widget.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

EVENTS_PATH = Path(os.environ.get("METRICS_EVENTS_PATH", "metrics/events.jsonl"))
SCHEMA_VERSION = 1

# USD per 1K tokens; override with METRICS_PRICE_IN / METRICS_PRICE_OUT.
PRICE_IN_PER_1K = Decimal(os.environ.get("METRICS_PRICE_IN", "0.003"))
PRICE_OUT_PER_1K = Decimal(os.environ.get("METRICS_PRICE_OUT", "0.015"))


@dataclass(slots=True)
class TaskEvent:
    """One instrumented task execution."""

    task_id: str
    task_type: str
    duration_ms: int
    token_in: int
    token_out: int
    retry_count: int
    tool_call_count: int
    started_at: str
    finished_at: str
    success: bool = True
    model: str = ""
    cost_usd: str = field(default="")
    schema_version: int = SCHEMA_VERSION
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)


def compute_cost(token_in: int, token_out: int) -> Decimal:
    return (
        Decimal(token_in) * PRICE_IN_PER_1K / Decimal(1000)
        + Decimal(token_out) * PRICE_OUT_PER_1K / Decimal(1000)
    ).quantize(Decimal("0.000001"))


class EventSink:
    """Append-only, thread-safe JSONL writer with buffered flushes."""

    def __init__(self, path: Path = EVENTS_PATH, buffer_size: int = 64) -> None:
        self.path = path
        self.buffer_size = buffer_size
        self._lock = threading.Lock()
        self._buffer: list[str] = []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atexit.register(self.flush)

    def write(self, event: TaskEvent) -> None:
        with self._lock:
            self._buffer.append(event.to_json())
            if len(self._buffer) >= self.buffer_size:
                self._flush_locked()

    def _flush_locked(self) -> None:
        if not self._buffer:
            return
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(self._buffer) + "\n")
        self._buffer.clear()

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()


_sink = EventSink()


def record(event: TaskEvent) -> TaskEvent:
    _sink.write(event)
    return event


@contextmanager
def instrument(
    task_type: str,
    *,
    model: str = "",
    task_id: Optional[str] = None,
    **extra: Any,
) -> Iterator[dict[str, Any]]:
    """Context manager that times a task and emits a TaskEvent on exit.

    The yielded dict is the mutable accumulator the task fills in:

        with instrument("code_edit", model="gpt-x") as acc:
            acc["token_in"] += 1200
            acc["tool_call_count"] += 1
    """
    acc: dict[str, Any] = {
        "token_in": 0,
        "token_out": 0,
        "retry_count": 0,
        "tool_call_count": 0,
        "success": True,
    }
    started = time.perf_counter()
    started_at = time.time()
    try:
        yield acc
    except BaseException:
        acc["success"] = False
        raise
    finally:
        duration_ms = int((time.perf_counter() - started) * 1000)
        token_in = int(acc["token_in"])
        token_out = int(acc["token_out"])
        record(
            TaskEvent(
                task_id=task_id or uuid.uuid4().hex,
                task_type=task_type,
                duration_ms=duration_ms,
                token_in=token_in,
                token_out=token_out,
                retry_count=int(acc["retry_count"]),
                tool_call_count=int(acc["tool_call_count"]),
                started_at=time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(started_at)),
                finished_at=time.strftime(
                    "%Y-%m-%dT%H:%M:%S", time.gmtime(time.time())
                ),
                success=bool(acc["success"]),
                model=model,
                cost_usd=str(compute_cost(token_in, token_out)),
                extra=extra,
            )
        )


def track(fn: Callable) -> Callable:
    """Decorator form of :func:`instrument`, keyed on the qualified name."""

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with instrument(f"{fn.__module__}.{fn.__qualname__}"):
            return fn(*args, **kwargs)

    wrapper.__wrapped__ = fn  # type: ignore[attr-defined]
    return wrapper
```

```python
# src/metrics/report.py
"""Distributional reporting over `metrics/events.jsonl`.

Binary success rate is saturated, so reports are built on latency
percentiles (p50/p95/p99), cost per task, and a 7-day moving average per
task-type.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Sequence

EVENTS_PATH = Path("metrics/events.jsonl")
WINDOW_DAYS = 7


def _pct(sorted_vals: Sequence[float], q: float) -> float:
    """Nearest-rank percentile on a pre-sorted sequence."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = q * (len(sorted_vals) - 1)