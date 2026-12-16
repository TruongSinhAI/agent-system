```python
"""Automatic post-task knowledge capture and retrieval.

After every task completes, a compact record of that task is serialized into
``knowledge/entries.jsonl``.  Records are deduplicated by the signature
``prompt_hash + tools_used`` and the store is capped at ``MAX_ENTRIES`` with
LRU eviction (least-recently-*read* entries are dropped first).

The same store backs ``KnowledgeBase.query()``, which injects the top-3 most
similar prior successes into the next task's system prompt.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_KNOWLEDGE_PATH = Path("knowledge") / "entries.jsonl"
MAX_ENTRIES = 5000
INJECT_TOP_N = 3
SUMMARY_MAX_CHARS = 400

ENTRY_FIELDS: Tuple[str, ...] = (
    "task_type",
    "prompt_hash",
    "tools_used",
    "steps",
    "duration_ms",
    "tokens",
    "output_summary",
    "success",
)


# --------------------------------------------------------------------------
# Entry model
# --------------------------------------------------------------------------


@dataclass
class Entry:
    """One captured task record."""

    task_type: str
    prompt_hash: str
    tools_used: List[str] = field(default_factory=list)
    steps: int = 0
    duration_ms: int = 0
    tokens: int = 0
    output_summary: str = ""
    success: bool = False
    # bookkeeping (never serialized)
    hits: int = 0
    last_used: float = field(default_factory=time.time)

    # -- construction -----------------------------------------------------

    @classmethod
    def from_capture(
        cls,
        task_type: str,
        prompt: str,
        tools_used: Iterable[str],
        steps: int,
        duration_ms: int,
        tokens: int,
        output_summary: str,
        success: bool,
    ) -> "Entry":
        return cls(
            task_type=str(task_type),
            prompt_hash=hash_prompt(prompt),
            tools_used=normalize_tools(tools_used),
            steps=int(steps),
            duration_ms=int(duration_ms),
            tokens=int(tokens),
            output_summary=truncate(output_summary, SUMMARY_MAX_CHARS),
            success=bool(success),
        )

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Entry":
        known = {f.name for f in fields(cls)}
        return cls(
            task_type=str(raw.get("task_type", "")),
            prompt_hash=str(raw.get("prompt_hash", "")),
            tools_used=normalize_tools(raw.get("tools_used") or []),
            steps=int(raw.get("steps") or 0),
            duration_ms=int(raw.get("duration_ms") or 0),
            tokens=int(raw.get("tokens") or 0),
            output_summary=str(raw.get("output_summary") or ""),
            success=bool(raw.get("success", False)),
            hits=int(raw.get("hits") or 0),
            last_used=float(raw.get("last_used") or time.time()),
        )

    # -- serialization ----------------------------------------------------

    def to_dict(self, include_stats: bool = False) -> Dict[str, Any]:
        data: Dict[str, Any] = {name: getattr(self, name) for name in ENTRY_FIELDS}
        if include_stats:
            data["hits"] = self.hits
            data["last_used"] = self.last_used
        return data

    def to_jsonl(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    # -- identity ---------------------------------------------------------

    @property
    def signature(self) -> str:
        return dedup_signature(self.prompt_hash, self.tools_used)


def dedup_signature(prompt_hash: str, tools_used: Iterable[str]) -> str:
    """Stable dedup key: ``prompt_hash`` + sorted tool signature."""
    tool_sig = "+".join(normalize_tools(tools_used))
    return f"{prompt_hash}::{tool_sig}"


def hash_prompt(prompt: str) -> str:
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()[:16]


def normalize_tools(tools: Iterable[str]) -> List[str]:
    seen: "OrderedDict[str, None]" = OrderedDict()
    for tool in tools or []:
        name = str(tool).strip()
        if name:
            seen[name] = None
    return list(seen)


def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


# --------------------------------------------------------------------------
# Knowledge base
# --------------------------------------------------------------------------


class KnowledgeBase:
    """LRU-bounded, JSONL-backed store of prior task records."""

    def __init__(
        self,
        path: Optional[Path] = None,
        max_entries: int = MAX_ENTRIES,
        autoload: bool = True,
    ) -> None:
        self.path = Path(path) if path else DEFAULT_KNOWLEDGE_PATH
        self.max_entries = int(max_entries)
        self._entries: "OrderedDict[str, Entry]" = OrderedDict()
        self._dirty = False
        if autoload:
            self._load()

    # -- persistence ------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                entry = Entry.from_dict(raw)
                self._entries[entry.signature] = entry
        # keep only the newest max_entries if the file overshot
        if len(self._entries) > self.max_entries:
            for sig in list(self._entries)[: len(self._entries) - self.max_entries]:
                del self._entries[sig]

    def flush(self) -> None:
        if not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            for entry in self._entries.values():
                handle.write(entry.to_jsonl() + "\n")
        os.replace(tmp, self.path)
        self._dirty = False

    # -- mutation ---------------------------------------------------------

    def add(self, entry: Entry) -> bool:
        """Insert or refresh an entry.  Returns True when the store changed."""
        sig = entry.signature
        if sig in self._entries:
            existing = self._entries.pop(sig)
            entry.hits = existing.hits
            entry.last_used = time.time()
            self._entries[sig] = entry
            self._dirty = True
            self._evict()
            return True
        entry.last_used = time.time()
        self._entries[sig] = entry
        self._dirty = True
        self._evict()
        return True

    def _evict(self) -> None:
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def touch(self, entry: Entry) -> None:
        sig = entry.signature
        if sig in self._entries:
            self._entries.move_to_end(sig)
            self._entries[sig].hits += 1
            self._entries[sig].last_used = time.time()
            self._dirty = True

    def __len__(self) -> int:
        return len(self._entries)

    # -- retrieval --------------------------------------------------------

    def query(self, task_type: str, k: int = 5) -> List[Entry]:
        """Return the ``k`` most similar prior *successful* entries."""
        scored: List[Tuple[float, Entry]]