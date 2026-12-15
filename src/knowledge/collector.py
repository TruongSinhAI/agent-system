```python
"""Success-distillation pipeline.

Every successful task completion is funnelled through ``on_task_success``,
which serialises a distillation record to ``knowledge/entries.jsonl``.

Records are deduplicated by a stable ``task_signature`` hash.  For each
signature we keep the *canonical* variant -- the one with the lowest
duration (tie-broken by lowest token count) -- and bump a monotonic
``confidence`` counter every time the signature succeeds again.

Public API
----------
``Collector.record(task)``   -> persist one completed task
``Collector.top(category, k=3)`` -> retrieve the most confident entries
``on_task_success(task)``    -> hook, thin wrapper around ``Collector.record``
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

DEFAULT_PATH = Path(os.environ.get("KNOWLEDGE_ENTRIES", "knowledge/entries.jsonl"))


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _stable_hash(payload: Any) -> str:
    """Deterministic hash of an arbitrary JSON-serialisable payload."""
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# record
# --------------------------------------------------------------------------- #
@dataclass
class DistillEntry:
    """One canonical distillation of a repeated task signature."""

    task_signature: str
    signature_hash: str
    category: str
    tool_sequence: List[str] = field(default_factory=list)
    prompt_template: str = ""
    params: Dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    tokens_used: int = 0
    output_hash: str = ""
    confidence: int = 1
    first_seen: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)

    def to_jsonl(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, default=str)

    @classmethod
    def from_json(cls, raw: str) -> "DistillEntry":
        data = json.loads(raw)
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


# --------------------------------------------------------------------------- #
# collector
# --------------------------------------------------------------------------- #
class Collector:
    """Append-only distillation store backed by a JSONL file.

    The whole index lives in memory (signature_hash -> DistillEntry) so that
    ``top`` lookups are cheap; the file is rewritten compactly whenever the
    canonical variant of a signature improves.
    """

    def __init__(self, path: Path | str = DEFAULT_PATH, flush_every: int = 1) -> None:
        self.path = Path(path)
        self.flush_every = max(1, flush_every)
        self._index: Dict[str, DistillEntry] = {}
        self._lock = threading.RLock()
        self._pending = 0
        self._loaded = False

    # ---------------------------------------------------------------- io --- #
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = DistillEntry.from_json(line)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    self._index[entry.signature_hash] = entry
        self._loaded = True

    def _rewrite(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for entry in self._sorted():
                fh.write(entry.to_jsonl() + "\n")
        os.replace(tmp, self.path)

    # ------------------------------------------------------------- index --- #
    @staticmethod
    def _is_better(candidate: DistillEntry, incumbent: DistillEntry) -> bool:
        """Fastest wins; ties broken by lowest token usage."""
        if round(candidate.duration_ms, 3) != round(incumbent.duration_ms, 3):
            return candidate.duration_ms < incumbent.duration_ms
        return candidate.tokens_used < incumbent.tokens_used

    # ------------------------------------------------------------ record --- #
    def record(self, task: Mapping[str, Any]) -> DistillEntry:
        """Persist one completed task and return the canonical entry."""
        self._ensure_loaded()

        signature = str(task.get("task_signature") or _stable_hash(task.get("params", {})))
        sig_hash = _stable_hash(signature)
        category = str(task.get("category") or "uncategorized")

        tools = task.get("tool_sequence") or []
        if isinstance(tools, str):
            tools = [tools]

        entry = DistillEntry(
            task_signature=signature,
            signature_hash=sig_hash,
            category=category,
            tool_sequence=[str(t) for t in tools],
            prompt_template=str(task.get("prompt_template") or ""),
            params=dict(task.get("params") or {}),
            duration_ms=_as_float(task.get("duration_ms"), 0.0),
            tokens_used=_as_int(task.get("tokens_used"), 0),
            output_hash=str(task.get("output_hash") or _stable_hash(task.get("output"))),
        )

        with self._lock:
            incumbent = self._index.get(sig_hash)
            if incumbent is None:
                entry.confidence = 1
                self._index[sig_hash] = entry
            else:
                # confidence is monotonic per signature
                entry.confidence = incumbent.confidence + 1
                entry.first_seen = incumbent.first_seen
                entry.last_seen = time.time()
                # keep the fastest / lowest-token variant as canonical
                if self._is_better(entry, incumbent):
                    entry.first_seen = incumbent.first_seen
                    self._index[sig_hash] = entry
                else:
                    entry = incumbent
                    entry.confidence = incumbent.confidence
                    entry.last_seen = time.time()

            self._pending += 1
            if self._pending >= self.flush_every:
                self._rewrite()
                self._pending = 0
            return entry

    # --------------------------------------------------------------- top --- #
    def top(self, category: str, k: int = 3) -> List[DistillEntry]:
        """Return the ``k`` most confident entries for ``category``.

        Ordering: confidence desc, then duration asc, then tokens asc.
        """
        self._ensure_loaded()
        with self._lock:
            rows = [e for e in self._index.values() if e.category == category]
        rows.sort(key=lambda e: (-e.confidence, e.duration_ms, e.tokens_used))
        return rows[: max(0, k)]

    def get(self, task_signature: str) -> Optional[DistillEntry]:
        self._ensure_loaded()
        with self._lock:
            return self._index.get(_stable_hash(str(task_signature)))

    def all(self, category: Optional[str] = None) -> List[DistillEntry]:
        self._ensure_loaded()
        with self._lock:
            return self._sorted(category)

    def _sorted(self, category: Optional[str] = None) -> List[DistillEntry]:
        rows = [e for e in self._index.values() if category is None or e.category == category]
        rows.sort(key=lambda e: (-e.confidence, e.category, e.duration_ms))
        return rows

    def flush(self) -> None:
        with self._lock:
            self._rewrite()
            self._pending = 0

    def __len__(self) -> int:
        self._ensure_loaded()
        return len(self._index)


# --------------------------------------------------------------------------- #
# module-level singleton + hook
