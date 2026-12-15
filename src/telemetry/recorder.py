```python
"""Task executor with structured JSONL instrumentation.

Emits one record per task to logs/tasks.jsonl:

    {task_id, ts, task_type, duration_ms, tokens_in, tokens_out,
     tool_calls[], retries, cache_hit, error_class, verified}

Append is atomic (single write(2) to an O_APPEND fd, line-terminated) and
files are rotated daily with a 30-day retention window.

`--trace` additionally captures the full prompt/response for any task where
retries > 0 or duration_ms > the rolling p95, writing to logs/traces.jsonl.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Iterable, List, Optional

LOG_DIR = Path(os.environ.get("TASK_LOG_DIR", "logs"))
TASKS_FILE = LOG_DIR / "tasks.jsonl"
TRACES_FILE = LOG_DIR / "traces.jsonl"
RETENTION_DAYS = 30
P95_WINDOW = 1000  # rolling sample size for the p95 threshold


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_id: str
    ts: str
    task_type: str
    duration_ms: float
    tokens_in: int
    tokens_out: int
    tool_calls: List[str] = field(default_factory=list)
    retries: int = 0
    cache_hit: bool = False
    error_class: Optional[str] = None
    verified: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), ensure_ascii=False)


# --------------------------------------------------------------------------
# Atomic append + rotation
# --------------------------------------------------------------------------

class RotatingJSONL:
    """Line-oriented JSONL sink with atomic append and day-based rotation."""

    def __init__(self, path: Path, retention_days: int = RETENTION_DAYS) -> None:
        self.path = path
        self.retention_days = retention_days
        self._day: Optional[str] = None
        self._fd: Optional[int] = None
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _today(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _open(self) -> None:
        day = self._today()
        if self._fd is not None and day == self._day:
            return
        if self._fd is not None:
            os.close(self._fd)
        target = self.path if day == "1970-01-01" else self.path.with_suffix(
            f"{self.path.suffix}.{day}"
        )
        self._fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        self._day = day
        self._purge()

    def _purge(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.retention_days)).date()
        suffix_len = len("1970-01-01")
        for p in self.path.parent.glob(f"{self.path.name}.*"):
            stamp = p.name.split(".")[-1]
            if len(stamp) != suffix_len:
                continue
            try:
                if datetime.strptime(stamp, "%Y-%m-%d").date() < cutoff:
                    p.unlink(missing_ok=True)
            except ValueError:
                continue

    def append(self, line: str) -> None:
        self._open()
        payload = (line if line.endswith("\n") else line + "\n").encode()
        os.write(self._fd, payload)  # single syscall -> atomic for O_APPEND

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


# --------------------------------------------------------------------------
# p95 tracker
# --------------------------------------------------------------------------

class P95Tracker:
    def __init__(self, window: int = P95_WINDOW) -> None:
        self._samples: Deque[float] = deque(maxlen=window)

    def observe(self, duration_ms: float) -> None:
        self._samples.append(duration_ms)

    @property
    def p95(self) -> Optional[float]:
        if not self._samples:
            return None
        ordered = sorted(self._samples)
        idx = min(len(ordered) - 1, int(0.95 * len(ordered)))
        return ordered[idx]


# --------------------------------------------------------------------------
# Executor
# --------------------------------------------------------------------------

class InstrumentedExecutor:
    def __init__(
        self,
        tasks_sink: RotatingJSONL = RotatingJSONL(TASKS_FILE),
        traces_sink: Optional[RotatingJSONL] = None,
        trace: bool = False,
    ) -> None:
        self.tasks = tasks_sink
        self.traces = traces_sink if trace else None
        self.trace = trace
        self.p95 = P95Tracker()

    def run(self, task_type: str, prompt: str, fn: Callable[..., Any]) -> TaskRecord:
        task_id = uuid.uuid4().hex
        tool_calls: List[str] = []
        retries = 0
        error_class: Optional[str] = None
        tokens_in = tokens_out = 0
        cache_hit = False
        verified = False
        response: Any = None

        start = time.perf_counter()
        try:
            result = fn(prompt, on_tool_call=tool_calls.append)
            response = result
            tokens_in = getattr(result, "tokens_in", 0) or 0
            tokens_out = getattr(result, "tokens_out", 0) or 0
            cache_hit = bool(getattr(result, "cache_hit", False))
            retries = int(getattr(result, "retries", 0) or 0)
            verified = bool(getattr(result, "verified", False))
        except Exception as exc:  # noqa: BLE001
            error_class = type(exc).__name__
            response = {"error": str(exc)}
        finally:
            duration_ms = round((time.perf_counter() - start) * 1000, 3)

        self.p95.observe(duration_ms)

        record = TaskRecord(
            task_id=task_id,
            ts=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            task_type=task_type,
            duration_ms=duration_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tool_calls=tool_calls,
            retries=retries,
            cache_hit=cache_hit,
            error_class=error_class,
            verified=verified,
        )
        self.tasks.append(record.to_json())

        if self.trace and (retries > 0 or duration_ms > (self.p95.p95 or float("inf"))):
            self.traces.append(
                json.dumps(
                    {
                        "task_id": task_id,
                        "ts": record.ts,
                        "task_type": task_type,
                        "duration_ms": duration_ms,
                        "retries": retries,
                        "trigger": "retries" if retries > 0 else "p95",
                        "prompt": prompt,
                        "response": response,
                    },
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
            )

        return record

    def close(self) -> None:
        self.tasks.close()
        if self.traces is not None:
            self.traces.close()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Instrumented task executor")
    parser.add_argument("--trace", action="store_true",
                        help="capture full prompt/response for retries>0 or duration>p95")
    parser.add_argument("--log-dir", type=Path, default=LOG_DIR)
    args = parser.parse_args(list(argv)