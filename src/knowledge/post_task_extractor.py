```python
"""Post-task knowledge hook.

Fires after every completed task (success AND failure) and writes one
structured entry to ``data/knowledge/entries.jsonl``.

Schema (one JSON object per line)::

    {
      "id":          "kn_01HZX...",
      "ts":          "2025-01-01T12:00:00.000Z",
      "task_type":   "refactor",
      "prompt_hash": "sha256:...",
      "tools_used":  ["read_file", "edit_file"],
      "latency_ms":  1234,
      "tokens":      {"in": 0, "out": 0, "total": 0},
      "steps":       7,
      "outcome":     "success" | "failure" | "partial",
      "lesson":      "human/derived one-line takeaway",
      "tags":        ["refactor", "python"],
      "confidence":  0.0,
      "seen_count":  1
    }

Deduplication is by embedding cosine similarity: a new entry whose
embedding is > 0.92 similar to an existing entry is NOT appended; instead
the existing line's ``seen_count`` is incremented and the lesson/tags are
merged.

Wiring: see :func:`attach_to_task_runner`, which wraps the task runner so
the hook executes in the runner's ``finally`` block.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

DATA_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "data/knowledge"))
ENTRIES_PATH = DATA_DIR / "entries.jsonl"
COSINE_THRESHOLD = float(os.environ.get("KNOWLEDGE_COSINE_THRESHOLD", "0.92"))
EMBED_MODEL = os.environ.get("KNOWLEDGE_EMBED_MODEL", "local-hashing-384")

_SCHEMA_FIELDS = (
    "id",
    "ts",
    "task_type",
    "prompt_hash",
    "tools_used",
    "latency_ms",
    "tokens",
    "steps",
    "outcome",
    "lesson",
    "tags",
    "confidence",
)


# --------------------------------------------------------------------------- #
# embeddings
# --------------------------------------------------------------------------- #
def _embed(text: str, dim: int = 384) -> List[float]:
    """Deterministic embedding.

    Uses the configured embedder if one is registered, otherwise falls back
    to a hashed bag-of-ngrams vector so dedup works without a model server.
    """
    embedder = _EMBEDDER.get()
    if embedder is not None:
        return [float(x) for x in embedder(text)]

    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    grams = list(tokens) + [
        f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1)
    ]
    for g in grams:
        h = int(hashlib.sha256(g.encode()).hexdigest(), 16)
        vec[h % dim] += 1.0 / (1.0 + (h // dim) % 7)
    return _l2(vec)


def _l2(vec: Sequence[float]) -> List[float]:
    norm = sum(x * x for x in vec) ** 0.5
    if norm == 0.0:
        return list(vec)
    return [x / norm for x in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


class _EmbedderSlot:
    """Holds an optional callable[str] -> Sequence[float]."""

    def __init__(self) -> None:
        self._fn: Optional[Callable[[str], Sequence[float]]] = None

    def register(self, fn: Callable[[str], Sequence[float]]) -> None:
        self._fn = fn

    def get(self) -> Optional[Callable[[str], Sequence[float]]]:
        return self._fn


_EMBEDDER = _EmbedderSlot()


def register_embedder(fn: Callable[[str], Sequence[float]]) -> None:
    _EMBEDDER.register(fn)


# --------------------------------------------------------------------------- #
# entry construction
# --------------------------------------------------------------------------- #
def prompt_hash(prompt: str) -> str:
    return "sha256:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _new_id() -> str:
    return f"kn_{uuid.uuid4().hex[:20]}"


def _norm_tokens(value: Any) -> List[float]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [float(value.get(k, 0) or 0) for k in ("in", "out", "total")]
    if isinstance(value, (int, float)):
        return [0.0, 0.0, float(value)]
    return []


@dataclass
class TaskResult:
    """Everything the hook needs from a finished task."""

    task_type: str = "unknown"
    prompt: str = ""
    tools_used: Iterable[str] = field(default_factory=list)
    latency_ms: int = 0
    tokens: Any = 0
    steps: int = 0
    outcome: str = "success"
    lesson: str = ""
    tags: Iterable[str] = field(default_factory=list)
    confidence: float = 0.5
    error: Optional[str] = None

    def to_entry(self) -> Dict[str, Any]:
        tags = sorted({str(t).strip().lower() for t in self.tags if str(t).strip()})
        if self.task_type and self.task_type not in tags:
            tags.append(self.task_type)
        lesson = self.lesson.strip() or (self.error.strip() if self.error else "")
        return {
            "id": _new_id(),
            "ts": _now_iso(),
            "task_type": self.task_type,
            "prompt_hash": prompt_hash(self.prompt),
            "tools_used": sorted({str(t) for t in self.tools_used}),
            "latency_ms": int(self.latency_ms),
            "tokens": {
                "in": _norm_tokens(self.tokens)[0],
                "out": _norm_tokens(self.tokens)[1],
                "total": _norm_tokens(self.tokens)[2],
            },
            "steps": int(self.steps),
            "outcome": self.outcome,
            "lesson": lesson,
            "tags": tags,
            "confidence": max(0.0, min(1.0, float(self.confidence))),
            "seen_count": 1,
        }

    def embedding_text(self) -> str:
        return " | ".join(
            filter(
                None,
                [
                    self.task_type,
                    self.outcome,
                    self.lesson,
                    " ".join(self.tags),
                    " ".join(self.tools_used),
                ],
            )
        )


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #
class KnowledgeStore:
    def __init__(self, path: Path = ENTRIES_PATH) -> None:
        self.path = Path(path)

    # -- read ------------------------------------------------------------- #
    def load(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        out: List[Dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    # -- write ------------------------------------------------------------ #
    def _ensure_dir(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, entry: Dict[str, Any]) -> None:
        self._ensure_dir()
       