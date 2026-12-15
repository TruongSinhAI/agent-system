```python
"""Post-task ingestion hook: writes a structured, deduplicated record to the knowledge base.

Every completed task emits one record:

    {
        "task_signature":       "<normalized intent + tool sequence hash>",
        "tool_call_sequence":   ["tool.a", "tool.b", ...],
        "args_schema":          {"tool.a": {...}, ...},
        "duration_ms":          int,
        "token_cost":           int,
        "verification_result":  "pass" | "fail" | "skipped",
        "reuse_count":          int,
    }

Task text is normalized (lowercased, IDs/paths/numbers stripped) so that near-identical
tasks cluster onto one signature. Records are deduplicated by signature and the store is
capped at the top-N most frequent signatures per day, so the KB stays high-signal instead
of accumulating hundreds of near-identical rows.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

_ID_RE = re.compile(r"\b(?:[0-9a-f]{8,}|[0-9a-z]{6,}-[0-9a-z]{4,})\b", re.I)
_PATH_RE = re.compile(r"(?:~|/|\./)?(?:[\w.\-]+/)+[\w.\-]*")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]")

_STOPWORDS = frozenset(
    {
        "the", "a", "an", "to", "for", "of", "and", "or", "on", "in", "with",
        "please", "then", "that", "this", "it", "is", "be", "do", "does",
    }
)


def normalize_task_text(text: str) -> str:
    """Lowercase, strip IDs/paths/numbers, collapse whitespace, drop stopwords."""
    t = text.lower()
    t = _PATH_RE.sub(" ", t)
    t = _ID_RE.sub(" ", t)
    t = _NUM_RE.sub(" ", t)
    t = _PUNCT_RE.sub(" ", t)
    tokens = [tok for tok in _WS_RE.split(t) if tok and tok not in _STOPWORDS]
    return " ".join(tokens)


def tool_sequence_hash(sequence: Sequence[str]) -> str:
    joined = "->".join(sequence)
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()[:12]


def make_signature(normalized_intent: str, sequence: Sequence[str]) -> str:
    return f"{tool_sequence_hash(sequence)}:{normalized_intent[:64]}"


# ---------------------------------------------------------------------------
# Args schema extraction
# ---------------------------------------------------------------------------

def _type_of(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, (list, tuple, set)):
        return "array"
    if isinstance(value, dict):
        return "object"
    if value is None:
        return "null"
    return "string"


def build_args_schema(args: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        k: {"type": _type_of(v), "present": True}
        for k, v in sorted(args.items())
    }


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_signature: str
    tool_call_sequence: List[str]
    args_schema: Dict[str, Any]
    duration_ms: int
    token_cost: int
    verification_result: str
    reuse_count: int = 1
    last_seen: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_row(self) -> Dict[str, Any]:
        return {
            "task_signature": self.task_signature,
            "tool_call_sequence": self.tool_call_sequence,
            "args_schema": self.args_schema,
            "duration_ms": self.duration_ms,
            "token_cost": self.token_cost,
            "verification_result": self.verification_result,
            "reuse_count": self.reuse_count,
            "last_seen": self.last_seen,
        }


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------

class KnowledgeBase:
    """Deduplicating, frequency-capped store of task signatures."""

    def __init__(
        self,
        path: Path | str = "kb/tasks.jsonl",
        top_n_per_day: int = 50,
    ) -> None:
        self.path = Path(path)
        self.top_n_per_day = top_n_per_day
        self._lock = threading.Lock()
        self._by_signature: "OrderedDict[str, TaskRecord]" = OrderedDict()
        self._daily_counts: Dict[str, Counter] = {}

    # -- ingestion ---------------------------------------------------------

    def ingest(self, record: TaskRecord, day: Optional[str] = None) -> None:
        day = day or record.last_seen[:10]
        with self._lock:
            self._daily_counts.setdefault(day, Counter())[record.task_signature] += 1
            existing = self._by_signature.get(record.task_signature)
            if existing is None:
                self._by_signature[record.task_signature] = record
            else:
                existing.reuse_count += record.reuse_count
                existing.duration_ms += record.duration_ms
                existing.token_cost += record.token_cost
                existing.last_seen = record.last_seen
                if existing.verification_result != "pass":
                    existing.verification_result = record.verification_result
            self._enforce_cap(day)

    def _enforce_cap(self, day: str) -> None:
        counts = self._daily_counts[day]
        keep = {sig for sig, _ in counts.most_common(self.top_n_per_day)}
        for sig in list(self._by_signature):
            if sig not in keep and counts[sig] > 0:
                del self._by_signature[sig]

    # -- persistence -------------------------------------------------------

    def flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.path.open("w", encoding="utf-8") as fh:
            for rec in self._by_signature.values():
                fh.write(json.dumps(rec.to_row(), sort_keys=True) + "\n")

    def top_signatures(self, day: Optional[str] = None) -> List[Dict[str, Any]]:
        day = day or datetime.now(timezone.utc).date().isoformat()
        counts = self._daily_counts.get(day, Counter())
        out = []
        for sig, n in counts.most_common(self.top_n_per_day):
            rec = self._by_signature.get(sig)
            if rec:
                out.append({"task_signature": sig, "frequency": n, **rec.to_row()})
        return out


# ---------------------------------------------------------------------------
# Hook
# ---------------------------------------------------------------------------

class PostTaskIngestionHook:
    """Attach to a task runner; runs automatically after every completed task."""

    def __init__(
        self,
        kb: KnowledgeBase,
        on_error: Optional[Callable[[], None]] = None,
    ) -> None:
        self.kb = kb
        self.on_error = on_error

    def __call__(
        self,
        task_text: str,
        tool_calls: Iterable[Mapping[str, Any]],
        duration_ms: int,
        token_cost: int,
        verification_result: str = "skipped",
    ) -> Optional[TaskRecord]:
        try:
            sequence = [str(c.get("tool", "unknown")) for c in tool_calls]
            args_schema: Dict[str, Any] = {}
            for c in tool_calls:
                args = c.get("args") or {}
                args_schema[str(c.get("tool", "unknown"))] = build_args_schema(args)
            intent = normalize_task_text(task_text)
            record = TaskRecord(
                task_signature=make_signature(intent, sequence),
                tool_call_sequence=sequence,
                args_schema=args_schema,
                duration_ms=int(duration_ms),
                token_cost=int(token_cost),
                verification_result=verification_result,
            )
            self.kb.ing