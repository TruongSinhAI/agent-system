```python
"""Success-trace recorder.

Writes one JSONL row per completed task to `.system/traces/tasks.jsonl`.

The failure path was previously the only thing being logged; this module
mirrors it so that successes are captured with equal fidelity.

Trace level is controlled by the `--trace-level {off,summary,full}` flag
(or the `TRACE_LEVEL` environment variable). Default: `summary`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

TRACE_PATH = Path(".system/traces/tasks.jsonl")
TRACE_LEVELS = ("off", "summary", "full")
DEFAULT_TRACE_LEVEL = "summary"

# Fields present on every row, success or failure.
TRACE_FIELDS = (
    "task_id",
    "ts",
    "type",
    "prompt_hash",
    "tool_calls",
    "tokens_in",
    "tokens_out",
    "latency_ms",
    "retry_count",
    "self_reported_success",
    "verifier_verdict",
)


def resolve_trace_level(cli_value: Optional[str] = None) -> str:
    """Resolve the trace level from the CLI flag, falling back to the env var."""
    raw = cli_value if cli_value is not None else os.environ.get("TRACE_LEVEL")
    if raw is None:
        return DEFAULT_TRACE_LEVEL
    level = str(raw).strip().lower()
    if level not in TRACE_LEVELS:
        raise ValueError(
            f"invalid --trace-level {raw!r}; expected one of {', '.join(TRACE_LEVELS)}"
        )
    return level


def prompt_hash(prompt: str) -> str:
    """Stable hash of the prompt, mirroring the failure-path hashing."""
    normalized = " ".join((prompt or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


@dataclass
class ToolCall:
    name: str
    args: Dict[str, Any] = field(default_factory=dict)
    result: Optional[Any] = None
    ok: bool = True
    latency_ms: int = 0

    def to_summary(self) -> Dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "latency_ms": self.latency_ms}

    def to_full(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "args": self.args,
            "result": self.result,
            "ok": self.ok,
            "latency_ms": self.latency_ms,
        }


class TraceRecorder:
    """Append-only JSONL recorder for completed tasks."""

    def __init__(
        self,
        path: Path = TRACE_PATH,
        level: str = DEFAULT_TRACE_LEVEL,
        clock=time.time,
    ) -> None:
        if level not in TRACE_LEVELS:
            raise ValueError(f"invalid trace level {level!r}")
        self.path = Path(path)
        self.level = level
        self._clock = clock

    # -- public API ---------------------------------------------------

    def record_success(
        self,
        task_id: str,
        prompt: str,
        tool_calls: Iterable[ToolCall],
        tokens_in: int,
        tokens_out: int,
        latency_ms: int,
        retry_count: int,
        self_reported_success: bool,
        verifier_verdict: str,
    ) -> Optional[Dict[str, Any]]:
        return self._record(
            task_id=task_id,
            type="success",
            prompt=prompt,
            tool_calls=tool_calls,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_ms=latency_ms,
            retry_count=retry_count,
            self_reported_success=self_reported_success,
            verifier_verdict=verifier_verdict,
        )

    def record_failure(
        self,
        task_id: str,
        prompt: str,
        tool_calls: Iterable[ToolCall],
        tokens_in: int,
        tokens_out: int,
        latency_ms: int,
        retry_count: int,
        self_reported_success: bool,
        verifier_verdict: str,
    ) -> Optional[Dict[str, Any]]:
        return self._record(
            task_id=task_id,
            type="failure",
            prompt=prompt,
            tool_calls=tool_calls,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_ms=latency_ms,
            retry_count=retry_count,
            self_reported_success=self_reported_success,
            verifier_verdict=verifier_verdict,
        )

    # -- internals ----------------------------------------------------

    def _record(self, *, type: str, prompt: str, tool_calls: Iterable[ToolCall], **kw):
        if self.level == "off":
            return None

        calls = list(tool_calls)
        if self.level == "summary":
            rendered_calls = [c.to_summary() for c in calls]
        else:
            rendered_calls = [c.to_full() for c in calls]

        row: Dict[str, Any] = {
            "task_id": kw["task_id"],
            "ts": self._clock(),
            "type": type,
            "prompt_hash": prompt_hash(prompt),
            "tool_calls": rendered_calls,
            "tokens_in": kw["tokens_in"],
            "tokens_out": kw["tokens_out"],
            "latency_ms": kw["latency_ms"],
            "retry_count": kw["retry_count"],
            "self_reported_success": kw["self_reported_success"],
            "verifier_verdict": kw["verifier_verdict"],
        }

        if self.level == "full":
            row["tool_call_count"] = len(calls)
            row["prompt_chars"] = len(prompt or "")

        self._append(row)
        return row

    def _append(self, row: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(row, sort_keys=False, default=str)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument(
        "--trace-level",
        choices=TRACE_LEVELS,
        default=None,
        help=f"trace verbosity (default: {DEFAULT_TRACE_LEVEL})",
    )
    return p


def recorder_from_args(args: argparse.Namespace) -> TraceRecorder:
    return TraceRecorder(level=resolve_trace_level(args.trace_level))
```