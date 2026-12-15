```python
"""Task executor with success-trace distillation.

Every completed task is distilled into a normalized record appended to
`knowledge/base.jsonl`.  Records are deduplicated on
(prompt_hash, tool_sequence) so that repeated identical tasks collapse into
a single entry whose `count` field is incremented.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

KNOWLEDGE_PATH = os.path.join("knowledge", "base.jsonl")

_lock = threading.Lock()

# --------------------------------------------------------------------------
# Distiller
# --------------------------------------------------------------------------

REQUIRED_FIELDS = (
    "task_type",
    "prompt_hash",
    "tool_sequence",
    "latency_ms",
    "token_cost",
    "retry_count",
    "output_length",
    "timestamp",
)


def _normalize_tool_sequence(seq: Optional[Iterable[str]]) -> List[str]:
    if not seq:
        return []
    return [str(t) for t in seq]


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()[:16]


def distill(trace: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Emit at most one entry per task.

    Returns the record that was written (or updated), or ``None`` if the
    trace is unusable.  Identical (prompt_hash, tool_sequence) pairs collapse
    into a single entry with an incremented ``count``.
    """
    if not trace:
        return None

    tool_sequence = _normalize_tool_sequence(trace.get("tool_sequence"))
    prompt = trace.get("prompt", "") or ""
    prompt_hash = trace.get("prompt_hash") or _prompt_hash(prompt)

    record = {
        "task_type": trace.get("task_type", "unknown"),
        "prompt_hash": prompt_hash,
        "tool_sequence": tool_sequence,
        "latency_ms": int(trace.get("latency_ms", 0)),
        "token_cost": int(trace.get("token_cost", 0)),
        "retry_count": int(trace.get("retry_count", 0)),
        "output_length": int(trace.get("output_length", 0)),
        "timestamp": trace.get("timestamp") or time.time(),
    }

    key = (record["prompt_hash"], tuple(record["tool_sequence"]))

    with _lock:
        os.makedirs(os.path.dirname(KNOWLEDGE_PATH) or ".", exist_ok=True)

        existing: Dict[tuple, int] = {}
        lines: List[str] = []
        if os.path.exists(KNOWLEDGE_PATH):
            with open(KNOWLEDGE_PATH, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        lines.append(line)
                        continue
                    ekey = (
                        entry.get("prompt_hash"),
                        tuple(entry.get("tool_sequence") or []),
                    )
                    existing[ekey] = existing.get(ekey, 0) + 1
                    lines.append(line)

        if key in existing:
            record["count"] = existing[key] + 1
        else:
            record["count"] = 1

        lines.append(json.dumps(record, sort_keys=True))
        with open(KNOWLEDGE_PATH, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    return record


# --------------------------------------------------------------------------
# Executor
# --------------------------------------------------------------------------

STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_SUCCESS = "SUCCESS"
STATUS_FAILURE = "FAILURE"


class TaskResult:
    def __init__(
        self,
        task_type: str,
        prompt: str,
        tool_sequence: Sequence[str],
        latency_ms: int,
        token_cost: int,
        retry_count: int,
        output: str,
    ) -> None:
        self.task_type = task_type
        self.prompt = prompt
        self.tool_sequence = list(tool_sequence)
        self.latency_ms = latency_ms
        self.token_cost = token_cost
        self.retry_count = retry_count
        self.output = output


class Executor:
    def __init__(self) -> None:
        self.status = STATUS_PENDING

    # -- task completion hook -------------------------------------------
    def _on_task_complete(self, result: TaskResult) -> None:
        self.status = STATUS_SUCCESS
        distill(
            {
                "task_type": result.task_type,
                "prompt": result.prompt,
                "tool_sequence": result.tool_sequence,
                "latency_ms": result.latency_ms,
                "token_cost": result.token_cost,
                "retry_count": result.retry_count,
                "output_length": len(result.output or ""),
                "timestamp": time.time(),
            }
        )

    def run(self, result: TaskResult) -> str:
        self.status = STATUS_RUNNING
        # ... task execution ...
        self._on_task_complete(result)
        return self.status
```