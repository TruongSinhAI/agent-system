"""knowledge/base.py — self-bootstrapping task knowledge base.

Adds an automatic post-task capture hook: after every task completes, a
structured entry is appended to ``knowledge/entries.jsonl`` and its vector is
added to the in-memory / on-disk FAISS index at ``knowledge/index.faiss``.

Public surface
--------------
``KnowledgeStore.append(entry) -> entry``
    Persist one structured entry and index its embedding.
``KnowledgeStore.query(text, k=5) -> list[ScoredEntry]``
    Cosine-similarity search over indexed embeddings.
``capture_hook(result) -> entry``
    Post-task hook; wire via ``install_capture_hook(dispatcher)``.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

try:  # optional, fast path
    import numpy as np
except Exception:  # pragma: no cover - pure-python fallback
    np = None

try:  # optional, fast path
    import faiss
except Exception:  # pragma: no cover - pure-python fallback
    faiss = None


KNOWLEDGE_DIR = Path(os.environ.get("KB_DIR", "knowledge"))
ENTRIES_PATH = KNOWLEDGE_DIR / "entries.jsonl"
INDEX_PATH = KNOWLEDGE_DIR / "index.faiss"
EMBED_DIM = int(os.environ.get("KB_EMBED_DIM", 384))

ENTRY_FIELDS = (
    "task_id",
    "task_type",
    "intent",
    "tool_chain",
    "params_hash",
    "duration_ms",
    "token_cost",
    "retry_count",
    "validation_result",
    "timestamp",
)

PROMPT_CONTEXT_K = 3


# --------------------------------------------------------------------------- #
# embeddings
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> List[str]:
    out, buf = [], []
    for ch in (text or "").lower():
        if ch.isalnum() or ch == "_":
            buf.append(ch)
        else:
            if buf:
                out.append("".join(buf))
                buf = []
    if buf:
        out.append("".join(buf))
    return out


def embed(text: str, dim: int = EMBED_DIM) -> List[float]:
    """Deterministic hashed bag-of-words embedding (no model required)."""
    vec = [0.0] * dim
    for tok in _tokenize(text):
        h = int.from_bytes(hashlib.blake2b(tok.encode(), digest_size=8).digest(), "big")
        vec[h % dim] += 1.0
        vec[(h >> 16) % dim] -= 0.5
    norm = sum(v * v for v in vec) ** 0.5
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if np is not None:
        va, vb = np.asarray(a, dtype="float32"), np.asarray(b, dtype="float32")
        na, nb = float(np.linalg.norm(va)), float(np.linalg.norm(vb))
        return 0.0 if na == 0 or nb == 0 else float(va @ vb / (na * nb))
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return 0.0 if na == 0 or nb == 0 else dot / (na * nb)


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #
@dataclass
class ScoredEntry:
    entry: Dict[str, Any]
    score: float


@dataclass
class KnowledgeStore:
    """Append-only JSONL log plus a cosine-similarity vector index."""

    entries_path: Path = ENTRIES_PATH
    index_path: Path = INDEX_PATH
    dim: int = EMBED_DIM
    _entries: List[Dict[str, Any]] = field(default_factory=list, repr=False)
    _vectors: List[List[float]] = field(default_factory=list, repr=False)
    _index: Any = field(default=None, repr=False)
    _loaded: bool = field(default=False, repr=False)

    # -- lifecycle --------------------------------------------------------- #
    def _ensure_dirs(self) -> None:
        self.entries_path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        self._ensure_dirs()
        if self.entries_path.exists():
            with self.entries_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    self._entries.append(rec)
                    self._vectors.append(embed(rec.get("intent", ""), self.dim))
        if faiss is not None and self.index_path.exists():
            try:
                self._index = faiss.read_index(str(self.index_path))
            except Exception:
                self._index = None
        if self._index is None and faiss is not None and self._vectors:
            self._index = faiss.IndexFlatIP(self.dim)
            self._index.add(np.asarray(self._vectors, dtype="float32"))

    # -- write ------------------------------------------------------------- #
    def append(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Persist a structured entry and index its embedding."""
        self._load()
        rec = {k: entry.get(k) for k in ENTRY_FIELDS}
        rec["task_id"] = rec.get("task_id") or uuid.uuid4().hex
        rec["timestamp"] = rec.get("timestamp") or time.time()
        self._entries.append(rec)
        self._vectors.append(embed(rec.get("intent", ""), self.dim))
        self._ensure_dirs()
        with self.entries_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
        if faiss is not None:
            if self._index is None:
                self._index = faiss.IndexFlatIP(self.dim)
            self._index.add(np.asarray([self._vectors[-1]], dtype="float32"))
            faiss.write_index(self._index, str(self.index_path))
        return rec

    # -- read -------------------------------------------------------------- #
    def query(self, text: str, k: int = 5) -> List[ScoredEntry]:
        """Top-k entries by cosine similarity to ``text``."""
        self._load()
        if not self._entries:
            return []
        q = embed(text, self.dim)
        if faiss is not None and self._index is not None and self._index.ntotal == len(self._entries):
            scores, idxs = self._index.search(np.asarray([q], dtype="float32"), min(k, len(self._entries)))
            return [
                ScoredEntry(self._entries[i], float(s))
                for s, i in zip(scores[0], idxs[0])
                if i >= 0
            ]
        ranked = sorted(
            (_cosine(q, v), i) for i, v in enumerate(self._vectors)
        )
        ranked.reverse()
        return [ScoredEntry(self._entries[i], float(s)) for s, i in ranked[:k]]

    def __len__(self) -> int:
        self._load()
        return len(self._entries)


# --------------------------------------------------------------------------- #
# post-task capture hook + dispatcher wiring
# --------------------------------------------------------------------------- #
DEFAULT_STORE = KnowledgeStore()


def capture_hook(result: Dict[str, Any], store: KnowledgeStore = DEFAULT_STORE) -> Dict[str, Any]:
    """Write one structured entry for a just-completed task."""
    return store