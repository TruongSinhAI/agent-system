```python
"""SuccessTracer — persist one compact record per completed task.

Writes into the knowledge base at ``knowledge/entries/*.json``, sharing a single
write path with the failure logger so successes and failures land in the same
store. The store is capped at 500 entries with LRU eviction by recency, which
bootstraps the currently-empty knowledge base from the ~288 daily successes
instead of waiting for failures to accumulate.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

KNOWLEDGE_DIR = Path("knowledge")
ENTRIES_DIR = KNOWLEDGE_DIR / "entries"
MAX_ENTRIES = 500
ENTRY_SUFFIX = ".json"

RECORD_FIELDS = (
    "task_id",
    "timestamp",
    "task_type",
    "tool_sequence",
    "total_latency_ms",
    "token_count",
    "retry_count",
    "output_hash",
    "prompt_template_id",
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def hash_output(output: Any) -> str:
    """Stable short digest of a task output (content-addressable dedupe key)."""
    if isinstance(output, (bytes, bytearray)):
        payload = bytes(output)
    elif isinstance(output, str):
        payload = output.encode("utf-8", errors="replace")
    else:
        payload = json.dumps(output, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


@dataclass
class SuccessTracer:
    """Appends compact success records to the knowledge base."""

    entries_dir: Path = ENTRIES_DIR
    max_entries: int = MAX_ENTRIES
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _index: Optional[Dict[str, Path]] = field(default=None, repr=False)

    # ------------------------------------------------------------------ setup
    def __post_init__(self) -> None:
        self.entries_dir.mkdir(parents=True, exist_ok=True)
        self._index = None

    # ------------------------------------------------------------- write path
    def trace(
        self,
        task_id: str,
        task_type: str,
        tool_sequence: Sequence[str],
        total_latency_ms: int,
        token_count: int,
        retry_count: int,
        output: Any,
        prompt_template_id: str,
        timestamp: Optional[int] = None,
    ) -> Path:
        """Persist one compact success record. Returns the written path."""
        record = {
            "task_id": task_id,
            "timestamp": timestamp if timestamp is not None else _now_ms(),
            "task_type": task_type,
            "tool_sequence": list(tool_sequence),
            "total_latency_ms": int(total_latency_ms),
            "token_count": int(token_count),
            "retry_count": int(retry_count),
            "output_hash": hash_output(output),
            "prompt_template_id": prompt_template_id,
        }
        return self._write(record)

    def _write(self, record: Dict[str, Any]) -> Path:
        path = self.entries_dir / f"{record['task_id']}{ENTRY_SUFFIX}"
        with self._lock:
            tmp = path.with_suffix(path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(record, fh, separators=(",", ":"), sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            tmp.replace(path)
            if self._index is None:
                self._index = self._load_index()
            self._index[record["task_id"]] = path
            self._evict_if_over_cap()
        return path

    # -------------------------------------------------------------- eviction
    def _load_index(self) -> Dict[str, Path]:
        index: Dict[str, Path] = {}
        for path in self.entries_dir.glob(f"*{ENTRY_SUFFIX}"):
            if path.name.endswith(".tmp"):
                continue
            index[path.stem] = path
        return index

    def _evict_if_over_cap(self) -> None:
        assert self._index is not None
        overflow = len(self._index) - self.max_entries
        if overflow <= 0:
            return
        oldest = sorted(self._index.items(), key=lambda kv: self._recency(kv[1]))
        for task_id, path in oldest[:overflow]:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            self._index.pop(task_id, None)

    @staticmethod
    def _recency(path: Path) -> int:
        """Recency key: record timestamp when readable, else mtime."""
        try:
            with path.open("r", encoding="utf-8") as fh:
                return int(json.load(fh).get("timestamp", 0))
        except (OSError, ValueError, json.JSONDecodeError):
            try:
                return int(path.stat().st_mtime_ns)
            except OSError:
                return 0

    # ---------------------------------------------------------------- reads
    def entries(self) -> List[Dict[str, Any]]:
        with self._lock:
            if self._index is None:
                self._index = self._load_index()
            paths = list(self._index.values())
        out: List[Dict[str, Any]] = []
        for path in paths:
            try:
                with path.open("r", encoding="utf-8") as fh:
                    out.append(json.load(fh))
            except (OSError, json.JSONDecodeError):
                continue
        out.sort(key=lambda r: r.get("timestamp", 0))
        return out

    def __len__(self) -> int:
        with self._lock:
            if self._index is None:
                self._index = self._load_index()
            return len(self._index)


# ------------------------------------------------------- task completion hook
_tracer: Optional[SuccessTracer] = None
_tracer_lock = threading.Lock()


def get_tracer() -> SuccessTracer:
    global _tracer
    with _tracer_lock:
        if _tracer is None:
            _tracer = SuccessTracer()
        return _tracer


def on_task_completed(
    task_id: str,
    task_type: str,
    tool_sequence: Sequence[str],
    total_latency_ms: int,
    token_count: int,
    retry_count: int,
    output: Any,
    prompt_template_id: str,
) -> Path:
    """Shared completion hook: successes and failures take one write path."""
    path = get_tracer().trace(
        task_id=task_id,
        task_type=task_type,
        tool_sequence=tool_sequence,
        total_latency_ms=total_latency_ms,
        token_count=token_count,
        retry_count=retry_count,
        output=output,
        prompt_template_id=prompt_template_id,
    )
    log_failure_if_any(task_id, output)
    return path


def log_failure_if_any(task_id: str, output: Any) -> None:
    """Failure logger shares the same entries directory and cap."""
    if isinstance(output, dict) and output.get("ok") is False:
        get_tracer()._write(  # noqa: SLF001 - shared write path
            {
                "task_id": task_id,
                "timestamp": _now_ms(),
                "task_type": output.get("task_type", "unknown"),
                "tool_sequence": list(output.get("tool_sequence", [])),
                "total_latency_ms": int(output.get("total_latency_ms", 0)),
                "token_count": int(output.get("token_count", 0)),
                "retry_count": int(output.get("retry_count", 0)),
                "output_hash": hash_output(output.get("error")),
                "prompt_template_id": output.get("prompt_template_id", ""),
            }
        )
```