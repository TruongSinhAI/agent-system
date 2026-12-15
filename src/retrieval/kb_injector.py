"""Knowledge-retrieval injection layer.

Before each task is dispatched, the task description is embedded and the
top-k (k=3) nearest knowledge entries are retrieved by cosine similarity over
cached task embeddings.  Entries whose cosine similarity falls below the
configured threshold (0.72) are discarded.  Surviving entries are rendered as a
``## Proven Approaches`` block -- containing the approach, the tools used and
any noted pitfalls -- and prepended to the task prompt, truncated to fit
``kb.retrieval.max_tokens``.

Embeddings are cached in ``knowledge/index.faiss`` and the index is refreshed
incrementally as new JSONL records appear.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

try:  # optional, only used for exact token accounting
    import tiktoken  # type: ignore
except Exception:  # pragma: no cover - tiktoken is optional
    tiktoken = None  # type: ignore

try:
    import faiss  # type: ignore
    import numpy as np
except Exception:  # pragma: no cover - hard dependency at runtime
    faiss = None  # type: ignore
    np = None  # type: ignore

log = logging.getLogger(__name__)

APPROACHES_HEADING = "## Proven Approaches"


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


@dataclass
class RetrievalConfig:
    """Subset of config governing the knowledge-retrieval injection layer.

    Mirrors the ``kb.retrieval`` section::

        kb:
          retrieval:
            enabled: true
            max_tokens: 400
            top_k: 3
            similarity_threshold: 0.72
            index_path: knowledge/index.faiss
            corpus_path: knowledge/approaches.jsonl
    """

    enabled: bool = True
    max_tokens: int = 400
    top_k: int = 3
    similarity_threshold: float = 0.72
    index_path: Path = Path("knowledge/index.faiss")
    corpus_path: Path = Path("knowledge/approaches.jsonl")
    embedding_dim: int = 384

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "RetrievalConfig":
        raw = raw or {}
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kwargs: dict[str, Any] = {}
        for key, value in raw.items():
            if key not in known:
                continue
            if key in {"index_path", "corpus_path"}:
                kwargs[key] = Path(value)
            else:
                kwargs[key] = value
        return cls(**kwargs)

    def to_mapping(self) -> dict[str, Any]:
        out = asdict(self)
        out["index_path"] = str(self.index_path)
        out["corpus_path"] = str(self.corpus_path)
        return out


# --------------------------------------------------------------------------
# Knowledge entries
# --------------------------------------------------------------------------


@dataclass
class KnowledgeEntry:
    """A single previously-validated approach recovered from the JSONL corpus."""

    approach: str
    tools_used: list[str] = field(default_factory=list)
    pitfalls: list[str] = field(default_factory=list)
    text: str = ""
    uid: str = ""
    offset: int = 0

    @classmethod
    def from_record(cls, record: dict[str, Any], offset: int = 0) -> "KnowledgeEntry":
        approach = str(record.get("approach") or record.get("task") or "").strip()
        tools = record.get("tools_used") or record.get("tools") or []
        if isinstance(tools, str):
            tools = [t.strip() for t in tools.split(",") if t.strip()]
        pitfalls = record.get("pitfalls") or record.get("notes") or []
        if isinstance(pitfalls, str):
            pitfalls = [p.strip() for p in pitfalls.split(";") if p.strip()]
        text = approach or str(record.get("text") or "").strip()
        uid = str(
            record.get("id")
            or hashlib.sha1(f"{offset}:{text}".encode("utf-8")).hexdigest()[:16]
        )
        return cls(
            approach=approach,
            tools_used=[str(t) for t in tools],
            pitfalls=[str(p) for p in pitfalls],
            text=text,
            uid=uid,
            offset=offset,
        )

    def render(self) -> str:
        lines = [f"- {self.approach or self.text}"]
        if self.tools_used:
            lines.append(f"  - Tools used: {', '.join(self.tools_used)}")
        if self.pitfalls:
            lines.append("  - Pitfalls:")
            lines.extend(f"    - {p}" for p in self.pitfalls)
        return "\n".join(lines)


ScoredEntry = tuple[KnowledgeEntry, float]


# --------------------------------------------------------------------------
# Embedding
# --------------------------------------------------------------------------


class Embedder:
    """Deterministic, dependency-free embedder with an optional real backend.

    The default implementation produces L2-normalised bag-of-hashes vectors so
    that cosine similarity reduces to an inner product.  Swap in a sentence
    encoder by passing ``model=`` to the constructor.
    """

    def __init__(self, dim: int = 384, model: Any | None = None) -> None:
        self.dim = dim
        self.model = model

    def encode(self, texts: Sequence[str]) -> "np.ndarray":  # type: ignore[name-defined]
        if not texts:
            return np.zeros((0, self.dim), dtype="float32")
        if self.model is not None:
            vecs = self.model.encode(list(texts), normalize_embeddings=True)
            return np.asarray(vecs, dtype="float32")
        return np.stack([self._hash_embed(t) for t in texts]).astype("float32")

    def _hash_embed(self, text: str) -> "np.ndarray":  # type: ignore[name-defined]
        vec = np.zeros(self.dim, dtype="float32")
        tokens = [t for t in _tokenize(text) if t]
        for token in tokens:
            digest = hashlib.md5(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "little") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else