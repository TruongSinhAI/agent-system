```python
#!/usr/bin/env python3
"""Failure-capture hook and pattern diagnosis for the task runner.

The hook is deliberately passive: nothing fires until a task exits non-zero,
hits the wall-clock timeout, or fails schema validation.  When that happens a
single structured JSON line is appended to ``failures.jsonl``:

    {
      "task_id":         str,
      "stage":           str,          # "run" | "timeout" | "schema" | "hook"
      "exception_class": str,
      "traceback_tail":  str,          # last N frames, newest last
      "input_snapshot":  dict,
      "retry_count":     int,
      "resolved_by":     str | None
    }

``diagnose`` reads the same file, groups by (exception_class, stage) and prints
the five most recurring patterns together with a suggested fix for each.

Usage:
    python failure_hook.py run --task-id T-1 --stage run -- cmd ...
    python failure_hook.py diagnose [--path failures.jsonl] [--top 5]
    python failure_hook.py resolve --task-id T-1 --by "patch 4f2a1c"
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import subprocess
import sys
import tempfile
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

DEFAULT_FAILURES_PATH = "failures.jsonl"
TRACEBACK_TAIL_FRAMES = 12
INPUT_SNAPSHOT_BYTES = 4096


# --------------------------------------------------------------------------- #
# record model
# --------------------------------------------------------------------------- #
@dataclass
class FailureRecord:
    task_id: str
    stage: str
    exception_class: str
    traceback_tail: str
    input_snapshot: dict = field(default_factory=dict)
    retry_count: int = 0
    resolved_by: str | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "task_id": self.task_id,
                "stage": self.stage,
                "exception_class": self.exception_class,
                "traceback_tail": self.traceback_tail,
                "input_snapshot": self.input_snapshot,
                "retry_count": self.retry_count,
                "resolved_by": self.resolved_by,
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, line: str) -> "FailureRecord":
        payload = json.loads(line)
        return cls(
            task_id=str(payload.get("task_id", "")),
            stage=str(payload.get("stage", "")),
            exception_class=str(payload.get("exception_class", "")),
            traceback_tail=str(payload.get("traceback_tail", "")),
            input_snapshot=dict(payload.get("input_snapshot") or {}),
            retry_count=int(payload.get("retry_count", 0) or 0),
            resolved_by=payload.get("resolved_by"),
        )


# --------------------------------------------------------------------------- #
# capture hook
# --------------------------------------------------------------------------- #
def _traceback_tail(exc: BaseException | None = None, frames: int = TRACEBACK_TAIL_FRAMES) -> str:
    if exc is None:
        return ""
    lines = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    tail = lines.splitlines()[-frames:]
    return "\n".join(tail)


def _snapshot(value: Any) -> dict:
    """Best-effort, size-bounded snapshot of the inputs that were in flight."""
    try:
        if isinstance(value, (str, bytes)):
            text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
            return {"kind": type(value).__name__, "preview": text[:INPUT_SNAPSHOT_BYTES]}
        if isinstance(value, Mapping):
            return {
                "kind": "mapping",
                "keys": sorted(map(str, list(value)[:64])),
                "preview": json.dumps(dict(value), default=str, ensure_ascii=False)[:INPUT_SNAPSHOT_BYTES],
            }
        if isinstance(value, Sequence):
            return {
                "kind": "sequence",
                "len": len(value),
                "preview": json.dumps(list(value)[:32], default=str, ensure_ascii=False)[:INPUT_SNAPSHOT_BYTES],
            }
        return {"kind": type(value).__name__, "preview": repr(value)[:INPUT_SNAPSHOT_BYTES]}
    except Exception:  # never let snapshotting break the hook
        return {"kind": "unserialisable"}


class FailureCapture:
    """Context manager / decorator that appends one record per failure."""

    def __init__(
        self,
        task_id: str,
        stage: str = "run",
        path: str | os.PathLike = DEFAULT_FAILURES_PATH,
        retry_count: int = 0,
        inputs: Any = None,
        on_record: Callable[[FailureRecord], None] | None = None,
    ) -> None:
        self.task_id = task_id
        self.stage = stage
        self.path = str(path)
        self.retry_count = retry_count
        self.inputs = inputs
        self.on_record = on_record

    # -- writing ---------------------------------------------------------- #
    def write(self, record: FailureRecord) -> FailureRecord:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(record.to_json() + "\n")
        if self.on_record is not None:
            try:
                self.on_record(record)
            except Exception:
                pass
        return record

    # -- context manager -------------------------------------------------- #
    def __enter__(self) -> "FailureCapture":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            return False
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)) and not isinstance(exc, BaseException):
            return False
        self.write(
            FailureRecord(
                task_id=self.task_id,
                stage=self.stage,
                exception_class=exc_type.__name__ if exc_type else "UnknownError",
                traceback_tail=_traceback_tail(exc),
                input_snapshot=_snapshot(self.inputs),
                retry_count=self.retry_count,
            )
        )
        return False  # propagate; the hook records, it does not swallow

    # -- decorator -------------------------------------------------------- #
    def wrap(self, func: Callable[..., Any]) -> Callable[..., Any]:
        def inner(*args: Any, **kwargs: Any) -> Any:
            with FailureCapture(
                task_id=self.task_id,
                stage=self.stage,
                path=self.path,
                retry_count=self.retry_count,
                inputs={"args": args, "kwargs": kwargs},
                on_record=self.on_record,
            ):
                return func(*args, **kwargs)

        inner.__name__ = getattr(func, "__name__", "wrapped")
        return inner


@contextmanager
def capture_failure(
    task_id: str,
    stage: str = "run",
    path: str = DEFAULT_FAILURES_PATH,
    retry_count: int = 0,
    inputs: Any = None,
) -> Iterator[None]:
    with FailureCapture(task_id, stage, path, retry_count, inputs):
        yield


# --------------------------------------------------------------------------- #
# the three firing conditions
# --------------------------------------------------------------------------- #
class TimeoutFailure(Exception):
    """Raised internally when a subprocess exceeds its deadline."""


class SchemaValidationError(Exception):
    """Raised internally when a payload fails schema validation."""


def run_task(
    argv: Sequence[str],
    task_id: str,
    timeout: float | None = None,
    retry_count: int = 0,
    path: str = DEFAULT_FAILURES_PATH,
    inputs: Any = None,
) -> int:
    """Run *argv*; record non-zero exit, timeout, or schema error."""
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        FailureCapture(task_id, "timeout", path, retry_count, inputs).write(
            FailureRecord(
                task_id=task_id,
                stage="timeout",
                exception_class="TimeoutExpired",
                traceback_tail=_traceback_tail(TimeoutFailure(f"exceeded {timeout}s")),
                input_snapshot=_snapshot({"argv": list(argv), "timeout": timeout}),
                retry_count=retry_count,
            )
        )
        return 124
    if proc.returncode != 0:
        FailureCapture(task_id, "run", path, retry_count, inputs).write(
            FailureRecord(
                task_id=task_id,
                stage="run",
                exception_class="NonZeroExit",
                traceback