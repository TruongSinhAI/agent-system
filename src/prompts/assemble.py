```python
"""Task runner with retrieval-augmented prompt assembly.

Before each task we build a stable *input signature* for the request, query the
knowledge base for similar past work, and inject a `<precedent>` block into the
prompt when the retrieval is confident enough to be useful.

Retrieval is deliberately conservative: if the KB is empty, or if the best
matching entry scores below `MIN_SIMILARITY`, nothing is injected. Injecting
weak precedent tends to drag the model toward unrelated task types, so noise is
worse than no context at all.

Every outcome record carries `kb_hits` and `kb_top_score` so that retrieval
quality can be measured over time rather than assumed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Protocol, Sequence

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

KB_TOP_K = 3
MIN_SIMILARITY = 0.55
MAX_PRECEDENT_ENTRIES = 3
MAX_STEPS_SHOWN = 6


# ---------------------------------------------------------------------------
# Input signature
# ---------------------------------------------------------------------------

_STOPWORD_RE = re.compile(r"[^a-z0-9\s]+")
_WHITESPACE_RE = re.compile(r"\s+")
_BOILERPLATE_KEYS = {
    "request_id",
    "trace_id",
    "timestamp",
    "created_at",
    "nonce",
    "session_id",
    "user_id",
}


def _normalize_token(token: str) -> str:
    return _WHITESPACE_RE.sub(" ", _STOPWORD_RE.sub(" ", token).strip())


def canonicalize_payload(payload: Any) -> Any:
    """Reduce a payload to the parts that actually determine task shape.

    Identifiers, timestamps and other volatile fields are dropped so that two
    structurally identical requests produce the same signature and therefore
    retrieve the same precedent.
    """
    if isinstance(payload, Mapping):
        out: dict[str, Any] = {}
        for key in sorted(payload, key=str):
            if str(key).lower() in _BOILERPLATE_KEYS:
                continue
            value = canonicalize_payload(payload[key])
            if value in (None, "", [], {}):
                continue
            out[str(key)] = value
        return out
    if isinstance(payload, (list, tuple, set)):
        items = [canonicalize_payload(item) for item in payload]
        return [item for item in items if item not in (None, "", [], {})]
    if isinstance(payload, str):
        normalized = _normalize_token(payload)
        return normalized or None
    return payload


def _signature_tokens(signature: Mapping[str, Any]) -> list[str]:
    tokens: list[str] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                tokens.append(f"{path}.{key}")
                walk(value, f"{path}.{key}")
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value, f"{path}[]")
        elif node is not None:
            text = _normalize_token(str(node))
            if text:
                tokens.extend(text.split())

    walk(dict(signature), "")
    return [token for token in tokens if token]


def compute_input_signature(task: "Task") -> dict[str, Any]:
    """Return a hash-stable signature describing the *type* of this task."""
    payload = canonicalize_payload(task.payload)
    blob = json.dumps({"kind": task.kind, "payload": payload}, sort_keys=True, default=str)
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    return {
        "kind": task.kind,
        "payload": payload,
        "signature": digest,
        "digest_short": digest[:12],
    }


def build_retrieval_query(signature: Mapping[str, Any]) -> str:
    """Turn a signature into a natural-language query for the KB."""
    tokens = _signature_tokens(signature)
    seen: set[str] = set()
    ordered: list[str] = []
    for token in tokens:
        if token not in seen:
            seen.add(token)
            ordered.append(token)
    query = " ".join([signature.get("kind", "task"), *ordered[:40]])
    return query.strip() or "task"


# ---------------------------------------------------------------------------
# Knowledge base protocol
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KBEntry:
    entry_id: str
    signature: str
    steps: Sequence[str]
    score: float
    pitfalls: Sequence[str] = field(default_factory=tuple)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "KBEntry":
        return cls(
            entry_id=str(record.get("entry_id") or record.get("id") or ""),
            signature=str(record.get("signature", "")),
            steps=tuple(record.get("steps", ()) or ()),
            score=float(record.get("score", 0.0) or 0.0),
            pitfalls=tuple(record.get("pitfalls", ()) or ()),
            metadata=dict(record.get("metadata", {}) or {}),
        )


class KnowledgeBase(Protocol):
    def search(self, query: str, k: int = ...) -> Sequence[Mapping[str, Any]]:
        ...

    def __len__(self) -> int:
        ...


# ---------------------------------------------------------------------------
# Retrieval result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetrievalResult:
    injected: bool
    hits: int
    top_score: float
    entries: tuple[KBEntry, ...] = ()
    reason: str = ""
    query: str = ""

    @property
    def measured(self) -> bool:
        """True when a retrieval was actually attempted (vs. skipped on empty KB)."""
        return self.query != ""


def format_precedent(entries: Sequence[KBEntry]) -> str:
    """Render retrieved entries as a single `<precedent>` block."""
    lines: list[str] = ["<precedent>"]
    for entry in list(entries)[:MAX_PRECEDENT_ENTRIES]:
        steps = [str(step).strip() for step in entry.steps if str(step).strip()]
        if not steps:
            continue
        steps_text = "; ".join(steps[:MAX_STEPS_SHOWN])
        line = f"Previously successful approach for this task type: {steps_text}; score {entry.score:.2f}"
        pitfalls = [str(p).strip() for p in entry.pitfalls if str(p).strip()]
        if pitfalls:
            line += f"; avoided: {', '.join(pitfalls[:MAX_STEPS_SHOWN])}"
        lines.append(line)
    lines.append("</precedent>")
    block = "\n".join(lines)
    return block if len(lines) > 2 else ""


# ---------------------------------------------------------------------------
# Task runner
# ---------------------------------------------------------------------------


@dataclass
class Task:
    kind: str
    payload: Mapping[str, Any]
    prompt: str = ""


@dataclass
class OutcomeRecord:
    task_kind: str
    signature_short: str
    kb_hits: int = 0
    kb_top_score: float = 0.0
    kb_injected: bool = False
    kb_reason: str = ""
    kb_query: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "task_kind": self.task_kind,
            "signature": self.signature_short,
            # Retrieval quality is measured off these two fields.
            "kb_hits": self.kb_hits,
            "kb_top_score": self.kb_top_score,
            "kb_injected": self.kb_injected,
        }
        if self.kb_reason:
            data["kb_reason"] = self.kb_reason
        if self.kb_query:
            data["kb_query"] = self.kb_query
        data.update(self.extra)
        return data


class TaskRunner:
    def __init__(
        self,
        kb: KnowledgeBase,
        *,
        top_k: int = KB_TOP_K,
        min_similarity: float = MIN_SIMILARITY,
        on_outcome=None,
    ) -> None:
        self.kb = kb
