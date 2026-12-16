"""Post-task knowledge-capture hook.

Writes one JSONL record per completed task to `knowledge/base.jsonl`:

    {task_id, task_type, prompt_hash, tool_sequence, duration_ms,
     token_cost, retry_count, output_checksum, timestamp}

When the same (prompt_hash, tool_sequence) pair is observed for the 3rd time,
the record is additionally promoted into `knowledge/patterns.jsonl` as a
reusable "proven procedure" entry carrying a confidence score.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

BASE_PATH = os.path.join("knowledge", "base.jsonl")
PATTERNS_PATH = os.path.join("knowledge", "patterns.jsonl")

PROMOTION_THRESHOLD = 3
BASE_FIELDS = (
    "task_id",
    "task_type",
    "prompt_hash",
    "tool_sequence",
    "duration_ms",
    "token_cost",
    "retry_count",
    "output_checksum",
    "timestamp",
)


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def output_checksum(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def normalize_tool_sequence(seq: Iterable[str]) -> List[str]:
    return [str(t) for t in seq]


@dataclass
class KnowledgeHook:
    base_path: str = BASE_PATH
    patterns_path: str = PATTERNS_PATH
    promotion_threshold: int = PROMOTION_THRESHOLD
    _counts: Dict[tuple, int] = field(default_factory=lambda: defaultdict(int))
    _loaded: bool = False

    # ------------------------------------------------------------------ I/O
    def _ensure_dir(self, path: str) -> None:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def _append(self, path: str, record: Dict[str, Any]) -> None:
        self._ensure_dir(path)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    def _load_counts(self) -> None:
        if self._loaded:
            return
        if os.path.exists(self.base_path):
            with open(self.base_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    key = (rec.get("prompt_hash"),
                           tuple(rec.get("tool_sequence") or []))
                    self._counts[key] += 1
        self._loaded = True

    # --------------------------------------------------------------- hook
    def on_task_complete(
        self,
        task_id: str,
        task_type: str,
        prompt: str,
        tool_sequence: Sequence[str],
        duration_ms: int,
        token_cost: int,
        retry_count: int,
        output: Any,
        timestamp: Optional[float] = None,
    ) -> Dict[str, Any]:
        self._load_counts()

        record = {
            "task_id": task_id,
            "task_type": task_type,
            "prompt_hash": prompt_hash(prompt),
            "tool_sequence": normalize_tool_sequence(tool_sequence),
            "duration_ms": int(duration_ms),
            "token_cost": int(token_cost),
            "retry_count": int(retry_count),
            "output_checksum": output_checksum(output),
            "timestamp": timestamp if timestamp is not None else time.time(),
        }

        self._append(self.base_path, record)

        key = (record["prompt_hash"], tuple(record["tool_sequence"]))
        self._counts[key] += 1
        occurrences = self._counts[key]

        if occurrences >= self.promotion_threshold:
            self._append(self.patterns_path, self._promote(record, occurrences))

        return record

    def _promote(self, record: Dict[str, Any], occurrences: int) -> Dict[str, Any]:
        return {
            "pattern_id": f"{record['prompt_hash']}-{'-'.join(record['tool_sequence'])}",
            "kind": "proven_procedure",
            "task_type": record["task_type"],
            "prompt_hash": record["prompt_hash"],
            "tool_sequence": record["tool_sequence"],
            "confidence": self._confidence(occurrences, record),
            "occurrences": occurrences,
            "avg_duration_ms": record["duration_ms"],
            "avg_token_cost": record["token_cost"],
            "retry_count": record["retry_count"],
            "output_checksum": record["output_checksum"],
            "promoted_at": record["timestamp"],
        }

    @staticmethod
    def _confidence(occurrences: int, record: Dict[str, Any]) -> float:
        base = min(1.0, occurrences / (PROMOTION_THRESHOLD * 4))
        retry_penalty = 0.05 * max(0, record["retry_count"])
        return round(max(0.0, min(1.0, base - retry_penalty)), 4)