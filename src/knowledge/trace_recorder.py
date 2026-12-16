```python
"""Success trace capture for the task executor.

Writes one JSON line per completed task to ``knowledge/traces/successes.jsonl``
so that every success — not only failures — is captured for later analysis.

Each record contains:
    task_id, timestamp, task_type, prompt_tokens, completion_tokens,
    latency_ms, tool_calls[], final_answer_hash, retry_count,
    self_reported_confidence

Also provides:
    * ``record_success_trace(task)`` — the single write entry point.
    * ``install_success_trace_hook(executor)`` — wires the writer into the
      task executor's completion hook.
    * ``--prune-days N`` CLI flag and a 50 MB size cap with rotation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

TRACE_PATH = Path("knowledge/traces/successes.jsonl")
MAX_TRACE_BYTES = 50 * 1024 * 1024  # 50 MB size cap
DEFAULT_PRUNE_DAYS = 90
ROTATION_SUFFIX = ".1"


@dataclass
class SuccessTrace:
    """Normalized shape of a single success record."""

    task_id: str
    timestamp: str
    task_type: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    tool_calls: list = field(default_factory=list)
    final_answer_hash: str = ""
    retry_count: int = 0
    self_reported_confidence: float = 0.0

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), separators=(",", ":"), sort_keys=True)

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "timestamp": self.timestamp,
            "task_type": self.task_type,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_ms": self.latency_ms,
            "tool_calls": list(self.tool_calls),
            "final_answer_hash": self.final_answer_hash,
            "retry_count": self.retry_count,
            "self_reported_confidence": self.self_reported_confidence,
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_final_answer(final_answer: Any) -> str:
    if final_answer is None:
        return ""
    if not isinstance(final_answer, (bytes, str)):
        final_answer = json.dumps(final_answer, sort_keys=True, default=str)
    if isinstance(final_answer, str):
        final_answer = final_answer.encode("utf-8")
    return hashlib.sha256(final_answer).hexdigest()


def _coerce_tool_calls(raw: Any) -> list:
    calls: list = []
    if not raw:
        return calls
    if isinstance(raw, Mapping):
        raw = [raw]
    for call in raw:
        if isinstance(call, Mapping):
            calls.append(
                {
                    "name": call.get("name") or call.get("tool") or "",
                    "arguments": call.get("arguments") or call.get("args") or {},
                    "ok": bool(call.get("ok", call.get("success", True))),
                }
            )
        else:
            calls.append({"name": str(call), "arguments": {}, "ok": True})
    return calls


def build_success_trace(task: Any) -> SuccessTrace:
    """Build a normalized trace from an arbitrary task/task-result object."""
    get = lambda *keys, default=None: next(  # noqa: E731
        (task[k] for k in keys if isinstance(task, Mapping) and k in task),
        getattr(task, keys[0], default),
    )

    return SuccessTrace(
        task_id=str(get("task_id", "id", default="")),
        timestamp=str(get("timestamp", default=_now_iso())),
        task_type=str(get("task_type", "type", default="unknown")),
        prompt_tokens=int(get("prompt_tokens", default=0) or 0),
        completion_tokens=int(get("completion_tokens", default=0) or 0),
        latency_ms=int(get("latency_ms", default=0) or 0),
        tool_calls=_coerce_tool_calls(get("tool_calls", "tools", default=[])),
        final_answer_hash=_hash_final_answer(get("final_answer", "answer", "result")),
        retry_count=int(get("retry_count", "retries", default=0) or 0),
        self_reported_confidence=float(get("self_reported_confidence", "confidence", default=0.0) or 0.0),
    )


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _rotate_if_needed(path: Path) -> None:
    """Rotate the trace file once it exceeds the 50 MB cap."""
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size < MAX_TRACE_BYTES:
        return
    rotated = path.with_suffix(path.suffix + ROTATION_SUFFIX)
    if rotated.exists():
        rotated.unlink()
    path.replace(rotated)


def _prune(path: Path, days: int) -> int:
    """Drop records older than ``days``. Returns number of lines removed."""
    if not path.exists() or days <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    kept: list[str] = []
    removed = 0
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                ts = datetime.fromisoformat(json.loads(stripped)["timestamp"])
            except (KeyError, ValueError, json.JSONDecodeError):
                kept.append(line)
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts >= cutoff:
                kept.append(line)
            else:
                removed += 1
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.writelines(kept)
    tmp.replace(path)
    return removed


def record_success_trace(
    task: Any,
    path: Path | str = TRACE_PATH,
    prune_days: int = DEFAULT_PRUNE_DAYS,
) -> SuccessTrace:
    """Append one JSON line for a completed task to the success trace file.

    Called from the task executor's completion hook so that every success is
    captured, not just failures.
    """
    trace = build_success_trace(task)
    target = Path(path)
    _ensure_parent(target)
    _rotate_if_needed(target)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(trace.to_json() + "\n")
    if prune_days:
        _prune(target, prune_days)
    return trace


def install_success_trace_hook(
    executor: Any,
    path: Path | str = TRACE_PATH,
    prune_days: int = DEFAULT_PRUNE_DAYS,
) -> Callable[[Any], SuccessTrace]:
    """Wire ``record_success_trace`` into the executor's completion hook."""
    hook = lambda task: record_success_trace(task, path=path, prune_days=prune_days)  # noqa: E731
    if hasattr(executor, "on_complete"):
        executor.on_complete = hook
    if hasattr(executor, "register_hook"):
        executor.register_hook("on_complete", hook)
    executor.success_trace_hook = hook
    return hook


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Success trace capture")
    parser.add_argument("--prune-days", type=int, default=DEFAULT_PRUNE_DAYS)
    parser.add_argument("--path", type=Path, default=TRACE_PATH)
    parser.add_argument("--rotate", action="store_true")
    args = parser.parse_args(argv)

    if args.rotate:
        _rotate_if_needed(args.path)
    removed = _prune(args.path, args.prune_days)
    print(f"pruned {removed} record(s) older than {args.prune_days} day(s)")
    return 0


if __name__