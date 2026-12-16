```python
"""
knowledge_hook.py

Automatic post-task knowledge hook.

Wires a non-blocking, fire-and-forget hook that runs after every task and
persists what it learned into the knowledge base (KB):

  * success            -> upsert a ``pattern`` entry keyed by task signature,
                          incrementing ``uses`` and maintaining a rolling
                          average of latency and token usage.
  * failure / near-miss -> write a ``lesson`` entry carrying
                          {signature, reason_code, attempted_tools,
                           error_text, resolution}.

Entries are capped at ``MAX_EXAMPLES`` (50) and are *merged* by key rather
than appended, so repeated outcomes coalesce into a single record with
updated statistics instead of growing unboundedly.

The hook is executed on a dedicated background worker so it can never block
or delay task execution, and it logs to its own logger/handler so that a KB
write failure is recorded separately and can never be attributed to (or
propagate into) the task itself.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import threading
import time
import traceback
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

MAX_EXAMPLES = 50
"""Hard cap on the number of examples retained per KB entry."""

KB_PATH = Path(os.environ.get("KB_PATH", ".kb/entries.json"))
HOOK_LOG_PATH = Path(os.environ.get("KB_HOOK_LOG", ".kb/hook.log"))
HOOK_QUEUE_SIZE = int(os.environ.get("KB_HOOK_QUEUE", 256))
NEAR_MISS_THRESHOLD = float(os.environ.get("KB_NEAR_MISS", 0.85))
NEAR_MISS_LATENCY_RATIO = float(os.environ.get("KB_NEAR_MISS_LATENCY", 2.0))


# --------------------------------------------------------------------------
# Hook logging (isolated from task logging)
# --------------------------------------------------------------------------

def _build_hook_logger() -> logging.Logger:
    """A logger that never shares handlers with the task logger."""
    logger = logging.getLogger("kb.hook")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        HOOK_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(HOOK_LOG_PATH, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [kb.hook] %(message)s")
        )
        logger.addHandler(handler)
    return logger


hook_log = _build_hook_logger()


# --------------------------------------------------------------------------
# Task result / signature
# --------------------------------------------------------------------------

@dataclass
class TaskResult:
    """The minimal contract the post-task hook consumes."""

    task_id: str
    kind: str = "task"
    signature: str = ""
    ok: bool = True
    near_miss: bool = False
    reason_code: str = ""
    attempted_tools: Sequence[str] = ()
    error_text: str = ""
    resolution: str = ""
    latency_ms: float = 0.0
    tokens: int = 0
    examples: List[Dict[str, Any]] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)

    def normalized_signature(self) -> str:
        if self.signature:
            return self.signature
        digest = hashlib.sha1(
            f"{self.kind}|{self.signature or self.error_text or self.task_id}".encode()
        ).hexdigest()[:12]
        return f"{self.kind}:{digest}"


# --------------------------------------------------------------------------
# Knowledge base store
# --------------------------------------------------------------------------

class KnowledgeBase:
    """Thread-safe, file-backed KB with merge-on-write semantics."""

    def __init__(self, path: Path = KB_PATH) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._entries: Dict[str, Dict[str, Any]] = self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if not self._path.exists():
            return {}
        try:
            with self._path.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            hook_log.warning("KB load failed, starting empty: %s", exc)
            return {}

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(self._entries, fh, indent=2, sort_keys=True)
        tmp.replace(self._path)

    # -- merge helpers -----------------------------------------------------

    @staticmethod
    def _merge_examples(existing: List[Dict[str, Any]],
                        incoming: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Merge by example id, never append past MAX_EXAMPLES."""
        merged: Dict[Any, Dict[str, Any]] = {}
        order: List[Any] = []
        for item in list(existing) + list(incoming):
            key = item.get("id", json.dumps(item, sort_keys=True, default=str))
            if key in merged:
                merged[key].update(item)
            else:
                merged[key] = dict(item)
                order.append(key)
        return [merged[k] for k in order[-MAX_EXAMPLES:]]

    @staticmethod
    def _rolling_average(old: float, new: float, count: int) -> float:
        """Incremental mean: old + (new - old) / count."""
        if count <= 1:
            return float(new)
        return float(old) + (float(new) - float(old)) / count

    # -- public API --------------------------------------------------------

    def upsert_pattern(self, signature: str, *,
                       latency_ms: float,
                       tokens: int,
                       examples: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
        with self._lock:
            entry = self._entries.get(signature) or {
                "type": "pattern",
                "signature": signature,
                "uses": 0,
                "avg_latency_ms": 0.0,
                "avg_tokens": 0.0,
                "examples": [],
                "created_at": time.time(),
            }
            entry["type"] = "pattern"
            entry["uses"] = int(entry.get("uses", 0)) + 1
            entry["avg_latency_ms"] = self._rolling_average(
                entry.get("avg_latency_ms", 0.0), latency_ms, entry["uses"]
            )
            entry["avg_tokens"] = self._rolling_average(
                entry.get("avg_tokens", 0.0), tokens, entry["uses"]
            )
            entry["examples"] = self._merge_examples(
                entry.get("examples", []), examples
            )
            entry["updated_at"] = time.time()
            self._entries[signature] = entry
            self._flush()
            return entry

    def upsert_lesson(self, signature: str, *,
                      reason_code: str,
                      attempted_tools: Sequence[str],
                      error_text: str,
                      resolution: str = "",
                      examples: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
        with self._lock:
            entry = self._entries.get(signature) or {
                "type": "lesson",
                "signature": signature,
                "uses": 0,