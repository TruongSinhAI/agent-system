"""Structured task logging.

Emits one JSON object per line (JSON Lines) with a fixed schema:

    task_id, task_type, ts, latency_ms, tokens_in, tokens_out,
    retry_count, kb_hit, quality_score, error_class

`error_class` is null on success. Free-text logging is replaced by this
single emitter; every log line is machine-readable.

CI usage (fails the build on any malformed or incomplete line):

    python structured_logging.py --check path/to/run.log
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, Optional

REQUIRED_KEYS = (
    "task_id",
    "task_type",
    "ts",
    "latency_ms",
    "tokens_in",
    "tokens_out",
    "retry_count",
    "kb_hit",
    "quality_score",
    "error_class",
)

_NULL_ERROR = "null"
_LOCK = threading.Lock()


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    ts: float
    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    retry_count: int = 0
    kb_hit: bool = False
    quality_score: Optional[float] = None
    error_class: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        payload = {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "ts": self.ts,
            "latency_ms": round(self.latency_ms, 3),
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "retry_count": self.retry_count,
            "kb_hit": self.kb_hit,
            "quality_score": self.quality_score,
            "error_class": self.error_class,
        }
        payload.update(self.extra)
        return payload


class StructuredEmitter:
    """Single sink for all task logging. One JSON object per line."""

    def __init__(self, stream=None, flush: bool = True) -> None:
        self._stream = stream if stream is not None else sys.stdout
        self._flush = flush

    def emit(self, record: TaskRecord) -> None:
        line = json.dumps(record.to_dict(), sort_keys=False, separators=(",", ":"))
        with _LOCK:
            self._stream.write(line + "\n")
            if self._flush:
                self._stream.flush()

    @contextmanager
    def task(
        self,
        task_type: str,
        task_id: Optional[str] = None,
        **initial: Any,
    ) -> Iterator[TaskRecord]:
        record = TaskRecord(
            task_id=task_id or uuid.uuid4().hex,
            task_type=task_type,
            ts=time.time(),
            **{k: v for k, v in initial.items() if k in TaskRecord.__dataclass_fields__},
        )
        start = time.perf_counter()
        try:
            yield record
        except Exception as exc:  # noqa: BLE001 - classify, never re-raise silently
            record.error_class = exc.__class__.__name__
            raise
        finally:
            record.latency_ms = (time.perf_counter() - start) * 1000.0
            self.emit(record)


def _emitter() -> StructuredEmitter:
    path = os.environ.get("TASK_LOG")
    if path:
        return StructuredEmitter(open(path, "a", encoding="utf-8"))
    return StructuredEmitter()


EMITTER = _emitter()


def log_task(task_type: str, **fields: Any) -> TaskRecord:
    """Emit a completed task record directly (no timing context)."""
    record = TaskRecord(
        task_id=fields.pop("task_id", None) or uuid.uuid4().hex,
        task_type=task_type,
        ts=time.time(),
    )
    for key, value in fields.items():
        if key in TaskRecord.__dataclass_fields__ and key != "extra":
            setattr(record, key, value)
        else:
            record.extra[key] = value
    EMITTER.emit(record)
    return record


# --------------------------------------------------------------------------
# CI check
# --------------------------------------------------------------------------


def check_line(line: str, lineno: int) -> Iterable[str]:
    """Yield human-readable problems for a single log line."""
    stripped = line.strip()
    if not stripped:
        return
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError as exc:
        yield f"line {lineno}: not valid JSON ({exc.msg} at col {exc.colno})"
        return
    if not isinstance(obj, dict):
        yield f"line {lineno}: expected a JSON object, got {type(obj).__name__}"
        return
    for key in REQUIRED_KEYS:
        if key not in obj:
            yield f"line {lineno}: missing required key '{key}'"
    if obj.get("error_class") == _NULL_ERROR:
        yield f"line {lineno}: error_class must be JSON null, not the string 'null'"


def check_file(path: str) -> int:
    problems = []
    with open(path, "r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            problems.extend(check_line(line, lineno))
    for problem in problems:
        print(f"[structured-log] {problem}", file=sys.stderr)
    if problems:
        print(
            f"[structured-log] FAIL: {len(problems)} problem(s) in {path}",
            file=sys.stderr,
        )
    else:
        print(f"[structured-log] OK: {path}", file=sys.stderr)
    return 1 if problems else 0


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Structured task log CI check")
    parser.add_argument("path", help="JSON Lines log file to validate")
    args = parser.parse_args(argv)
    return check_file(args.path)


if __name__ == "__main__":
    raise SystemExit(main())