```python
"""KB-aware task prompt composition.

Hybrid retrieval (BM25 over trigger keywords + embedding similarity over
lesson text) against knowledge/base.md is run before the system prompt is
composed. The top-3 entries scoring above 0.35 are appended under a
'## Prior lessons' block, and their ids are logged into the task record as
`kb_hits` so hit-rate can be measured later.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

KB_PATH = Path("knowledge/base.md")
TOP_K = 3
SCORE_THRESHOLD = 0.35
BM25_K1 = 1.5
BM25_B = 0.75
EMBEDDING_WEIGHT = 0.5  # blend: 0.5 * bm25_norm + 0.5 * cosine


@dataclass
class KbEntry:
    id: str
    trigger_keywords: list[str]
    lesson_text: str
    embedding: list[float] = field(default_factory=list)


@dataclass
class KbHit:
    id: str
    score: float
    bm25: float
    cosine: float


# --------------------------------------------------------------------------
# knowledge/base.md parsing
# --------------------------------------------------------------------------

_ENTRY_RE = re.compile(
    r"^##\s+(?P<id>\S+)\s*$"
    r"(?P<body>.*?)(?=^##\s|\Z)",
    re.MULTILINE | re.DOTALL,
)
_KEYWORDS_RE = re.compile(r"^\s*-\s*keywords\s*:\s*(?P<kw>.+)$", re.MULTILINE)


def load_kb(path: Path = KB_PATH) -> list[KbEntry]:
    """Parse knowledge/base.md into KbEntry objects."""
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    entries: list[KbEntry] = []
    for m in _ENTRY_RE.finditer(text):
        body = m.group("body")
        kw_match = _KEYWORDS_RE.search(body)
        keywords = (
            [k.strip().lower() for k in kw_match.group("kw").split(",")]
            if kw_match
            else []
        )
        lesson = _KEYWORDS_RE.sub("", body).strip()
        entries.append(
            KbEntry(
                id=m.group("id"),
                trigger_keywords=keywords,
                lesson_text=lesson,
                embedding=embed(lesson),
            )
        )
    return entries


# --------------------------------------------------------------------------
# retrieval components
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(s: str) -> list[str]:
    return _TOKEN_RE.findall(s.lower())


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def embed(text: str) -> list[float]:
    """Embedding for a lesson string. Swap in the project embedder if present."""
    try:  # pragma: no cover - optional dependency
        from embeddings import embed as _embed  # type: ignore

        return list(_embed(text))
    except Exception:
        # Deterministic hashed bag-of-words fallback so retrieval still works.
        vec = [0.0] * 256
        for tok in _tokenize(text):
            vec[hash(tok) % 256] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


class Bm25Index:
    def __init__(self, entries: Iterable[KbEntry]):
        self.entries = list(entries)
        self.docs = [_tokenize(e.lesson_text) for e in self.entries]
        self.lengths = [len(d) or 1 for d in self.docs]
        self.avgdl = sum(self.lengths) / len(self.docs) if self.docs else 1.0
        self.df: dict[str, int] = {}
        for d in self.docs:
            for term in set(d):
                self.df[term] = self.df.get(term, 0) + 1

    def score(self, query: str) -> list[float]:
        q_terms = _tokenize(query)
        n = len(self.docs)
        out = []
        for i, d in enumerate(self.docs):
            tf: dict[str, int] = {}
            for t in d:
                tf[t] = tf.get(t, 0) + 1
            s = 0.0
            for t in q_terms:
                if t not in tf:
                    continue
               idf = math.log(1 + (n - self.df.get(t, 0) + 0.5) / (self.df.get(t, 0) + 0.5))
                denom = tf[t] + BM25_K1 * (
                    1 - BM25_B + BM25_B * self.lengths[i] / self.avgdl
                )
                s += idf * (tf[t] * (BM25_K1 + 1)) / denom
            out.append(s)
        return out


def hybrid_retrieve(
    query: str,
    entries: Sequence[KbEntry],
    index: Bm25Index | None = None,
    top_k: int = TOP_K,
    threshold: float = SCORE_THRESHOLD,
) -> list[KbHit]:
    """BM25 over trigger keywords + embedding similarity over lesson text."""
    if not entries:
        return []
    index = index or Bm25Index(entries)
    bm25_scores = index.score(query)
    max_bm25 = max(bm25_scores) or 1.0

    q_emb = embed(query)
    hits: list[KbHit] = []
    for entry, bm25, doc in zip(entries, bm25_scores, index.docs):
        kw_terms = set(entry.trigger_keywords)
        kw_bonus = 0.0
        if kw_terms:
            overlap = kw_terms & set(_tokenize(query))
            kw_bonus = len(overlap) / len(kw_terms)
        bm25_norm = min(1.0, (bm25 / max_bm25) * (1.0 + kw_bonus))
        cos = _cosine(q_emb, entry.embedding)
        score = (1 - EMBEDDING_WEIGHT) * bm25_norm + EMBEDDING_WEIGHT * max(0.0, cos)
        if score > threshold:
            hits.append(KbHit(id=entry.id, score=score, bm25=bm25, cosine=cos))

    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:top_k]


# --------------------------------------------------------------------------
# prompt composition
# --------------------------------------------------------------------------

PRIOR_LESSONS_HEADER = "## Prior lessons"


def render_prior_lessons(hits: Sequence[KbHit], entries: dict[str, KbEntry]) -> str:
    if not hits:
        return ""
    lines = [PRIOR_LESSONS_HEADER]
    for h in hits:
        entry = entries.get(h.id)
        body = entry.lesson_text if entry else ""
        lines.append(f"- [{h.id}] (score {h.score:.2f}) {body}")
    return "\n".join(lines)


def compose_system_prompt(
    task,
    base_prompt: str,
    entries: Sequence[KbEntry],
    index: Bm25Index | None = None,
) -> tuple[str, list[KbHit]]:
    """Run retrieval, append '## Prior lessons', return (prompt, hits)."""
    hits = hybrid_retrieve(task.prompt, entries, index=index)
    prompt = base_prompt
    block = render_prior_lessons(hits, {e.id: e for e in entries})
    if block:
        prompt = f"{