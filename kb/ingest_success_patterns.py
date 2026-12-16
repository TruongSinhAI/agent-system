```python
"""Success-pattern ingestion pipeline.

Runs after each task completion and writes a knowledge base entry whenever a
task succeeds with a novel signature.

Signature = hash(normalized(task_type, tool_chain, input_schema, output_shape))

Entry schema:
    {signature, task_type, tool_chain, params_used, duration_ms, token_cost,
     output_hash, first_seen, times_reused, confidence}

Behaviour:
  * Skip entries whose signature already exists and increment times_reused.
  * Cap at 500 entries with LRU eviction keyed on (times_reused, recency).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

MAX_ENTRIES = 500


# --------------------------------------------------------------------------- #
# Normalization helpers
# --------------------------------------------------------------------------- #

def _normalize_json(value: Any) -> Any:
    """Recursively normalize a JSON-ish structure into a canonical form."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_normalize_json(v) for v in value]
    if isinstance(value, dict):
        return {
            str(k): _normalize_json(value[k])
            for k in sorted(value, key=lambda k: str(k))
        }
    return str(value)


def _canonical(value: Any) -> str:
    return json.dumps(_normalize_json(value), sort_keys=True, separators=(",", ":"))


def normalize_tool_chain(tool_chain: Sequence[str]) -> List[str]:
    """Lowercase, strip, drop empties, collapse consecutive duplicates."""
    out: List[str] = []
    for step in tool_chain or []:
        name = str(step).strip().lower()
        if not name:
            continue
        if out and out[-1] == name:
            continue
        out.append(name)
    return out


def normalize_input_schema(schema: Any) -> Any:
    """Keep only structural keys of an input schema; drop annotations."""
    if not isinstance(schema, dict):
        return _normalize_json(schema)
    keep = ("type", "items", "properties", "required", "enum", "additionalProperties")
    normalized: Dict[str, Any] = {}
    for key in keep:
        if key in schema:
            normalized[key] = _normalize_json(schema[key])
    if isinstance(normalized.get("properties"), dict):
        normalized["properties"] = {
            name: _normalize_json(spec) for name, spec in
            sorted(normalized["properties"].items())
        }
    return normalized


def normalize_output_shape(shape: Any) -> Any:
    """Reduce an output shape to a structural fingerprint."""
    if isinstance(shape, dict):
        return {k: normalize_output_shape(v) for k, v in sorted(shape.items())}
    if isinstance(shape, (list, tuple)):
        return [normalize_output_shape(v) for v in shape]
    return _normalize_json(shape)


def compute_signature(
    task_type: str,
    tool_chain: Sequence[str],
    input_schema: Any,
    output_shape: Any,
) -> str:
    """hash(normalized(task_type, tool_chain, input_schema, output_shape))."""
    payload = _canonical([
        str(task_type).strip().lower(),
        normalize_tool_chain(tool_chain),
        normalize_input_schema(input_schema),
        normalize_output_shape(output_shape),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_output_hash(output: Any) -> str:
    return hashlib.sha256(_canonical(output).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Knowledge base
# --------------------------------------------------------------------------- #

@dataclass
class PatternEntry:
    signature: str
    task_type: str
    tool_chain: List[str]
    params_used: Dict[str, Any]
    duration_ms: int
    token_cost: int
    output_hash: str
    first_seen: float
    times_reused: int = 1
    confidence: float = 0.5

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signature": self.signature,
            "task_type": self.task_type,
            "tool_chain": self.tool_chain,
            "params_used": self.params_used,
            "duration_ms": self.duration_ms,
            "token_cost": self.token_cost,
            "output_hash": self.output_hash,
            "first_seen": self.first_seen,
            "times_reused": self.times_reused,
            "confidence": self.confidence,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "PatternEntry":
        return cls(
            signature=str(raw["signature"]),
            task_type=str(raw["task_type"]),
            tool_chain=list(raw.get("tool_chain", [])),
            params_used=dict(raw.get("params_used", {})),
            duration_ms=int(raw.get("duration_ms", 0)),
            token_cost=int(raw.get("token_cost", 0)),
            output_hash=str(raw.get("output_hash", "")),
            first_seen=float(raw.get("first_seen", 0.0)),
            times_reused=int(raw.get("times_reused", 1)),
            confidence=float(raw.get("confidence", 0.5)),
        )


def _eviction_key(entry: PatternEntry, last_seen: float) -> tuple:
    """LRU ordering: fewest reuses first, then least recently seen."""
    return (entry.times_reused, last_seen)


class KnowledgeBase:
    """Bounded store of success patterns with LRU eviction."""

    def __init__(self, capacity: int = MAX_ENTRIES) -> None:
        self.capacity = capacity
        self._lock = threading.RLock()
        self._entries: "OrderedDict[str, PatternEntry]" = OrderedDict()
        self._last_seen: Dict[str, float] = {}

    # -- queries ------------------------------------------------------------ #

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __contains__(self, signature: str) -> bool:
        with self._lock:
            return signature in self._entries

    def get(self, signature: str) -> Optional[PatternEntry]:
        with self._lock:
            return self._entries.get(signature)

    def all_entries(self) -> List[PatternEntry]:
        with self._lock:
            return list(self._entries.values())

    # -- mutations ---------------------------------------------------------- #

    def touch(self, signature: str, now: float) -> None:
        with self._lock:
            self._last_seen[signature] = now

    def put(self, entry: PatternEntry, now: float) -> List[PatternEntry]:
        """Insert or reuse; evict LRU entries if over capacity."""
        evicted: List[PatternEntry] = []
        with self._lock:
            self._entries[entry.signature] = entry
            self._last_seen[entry.signature] = now
            self._entries.move_to_end(entry.signature)
            while len(self._entries) > self.capacity:
                victim_sig = min(
                    self._entries,
                    key=lambda s: _eviction_key(self._entries[s], self._last_seen[s]),
                )
                evicted.append(self._entries.pop(victim_sig))
                self._last_seen.pop(victim_sig, None)
        return evicted

    # -- persistence -------------------------------------------------------- #

    def dump(self) -> str:
        with self._lock:
            return json.dumps(
                [e.to_dict() for e in self._entries.values()],
                sort_keys=True,
                indent=2,
            )

    def load(self, payload: str) -> None:
        with self._lock:
            self._entries.clear()
            self._last_seen.clear()
            for raw in json.loads(payload):
                entry = PatternEntry.from_dict(raw)
                self._entries[entry.signature] = entry
                self._last_seen[entry.signature] = entry.first_seen


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #

@dataclass
class TaskResult:
    """The minimal shape the pipeline needs from a completed task."""
    task_type: str
    tool_chain: Sequence[str]
    input_schema: Any
    output_shape: Any
    output: Any = None
    params_used: Dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0
    token_cost: int = 0
    success: bool = True


@dataclass
class IngestOutcome:
    signature: str
    created: bool
    entry: PatternEntry
    evicted: List[PatternEntry] = field(default_factory=list)


class SuccessPatternPipeline:
    """