```python
"""Precedent retrieval for the planner.

Embeds an incoming task description + tool-set signature, compares it against
the resolved cases stored in ``knowledge/base.jsonl`` using cosine similarity,
and injects the top-k resolved step sequences into the planner prompt as a
"Prior successful approaches" block.

A confidence score (mean similarity of the retrieved precedents) is computed
and precedents are only injected when confidence > ``CONFIDENCE_THRESHOLD``
(0.72) so that weak / noisy matches never reach the planner.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Iterable, List, Sequence

KNOWLEDGE_BASE_PATH = os.environ.get(
    "PRECEDENT_KB_PATH", os.path.join("knowledge", "base.jsonl")
)
CONFIDENCE_THRESHOLD = 0.72
DEFAULT_K = 3
EMBEDDING_DIM = 512

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_STOPWORDS = frozenset(
    {
        "the", "a", "an", "and", "or", "to", "of", "for", "with", "on", "in",
        "is", "are", "be", "as", "at", "by", "from", "it", "this", "that",
    }
)


# --------------------------------------------------------------------------- #
# Embedding
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


def embed(text: str) -> List[float]:
    """Deterministic hashed bag-of-words embedding (no external deps).

    Swap this out for a real encoder by replacing the body; the retriever only
    relies on cosine similarity between vectors of equal length.
    """
    vec = [0.0] * EMBEDDING_DIM
    tokens = _tokenize(text)
    if not tokens:
        return vec
    for i, tok in enumerate(tokens):
        h = hash(tok)
        idx = h % EMBEDDING_DIM
        sign = 1.0 if (h >> 16) % 2 == 0 else -1.0
        vec[idx] += sign * (1.0 / math.sqrt(i + 1))
    return _l2_normalize(vec)


def _l2_normalize(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return list(vec)
    return [v / norm for v in vec]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Task signature
# --------------------------------------------------------------------------- #
@dataclass
class TaskSignature:
    """Everything we embed for a candidate task."""

    description: str
    tools: Sequence[str] = field(default_factory=list)
    domain: str = ""

    def to_text(self) -> str:
        parts = [self.description.strip()]
        if self.tools:
            parts.append("tools: " + ", ".join(sorted(self.tools)))
        if self.domain:
            parts.append("domain: " + self.domain.strip())
        return "\n".join(p for p in parts if p)


def make_task_signature(
    description: str, tools: Iterable[str] = (), domain: str = ""
) -> TaskSignature:
    return TaskSignature(
        description=description, tools=list(tools), domain=domain
    )


# --------------------------------------------------------------------------- #
# Knowledge base
# --------------------------------------------------------------------------- #
@dataclass
class Precedent:
    case_id: str
    text: str
    steps: List[str]
    similarity: float = 0.0

    def as_prompt_block(self) -> str:
        body = "\n".join(f"  {i + 1}. {s}" for i, s in enumerate(self.steps))
        return (
            f"[{self.case_id}] (similarity {self.similarity:.2f})\n{body}"
        )


def load_knowledge_base(path: str = KNOWLEDGE_BASE_PATH) -> List[Precedent]:
    precedents: List[Precedent] = []
    if not os.path.exists(path):
        return precedents
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = rec.get("task") or rec.get("description") or ""
            steps = rec.get("steps") or rec.get("resolved_steps") or []
            if not text or not steps:
                continue
            precedents.append(
                Precedent(
                    case_id=str(rec.get("id") or f"case-{lineno}"),
                    text=text,
                    steps=[str(s) for s in steps],
                )
            )
    return precedents


# --------------------------------------------------------------------------- #
# Retriever
# --------------------------------------------------------------------------- #
PRIOR_BLOCK_HEADER = "Prior successful approaches"


def retrieve_precedent(
    task_signature,
    k: int = DEFAULT_K,
    threshold: float = CONFIDENCE_THRESHOLD,
    kb_path: str = KNOWLEDGE_BASE_PATH,
    kb: Sequence[Precedent] | None = None,
):
    """Return ``(precedents, confidence)`` for the given task signature.

    ``precedents`` is empty whenever the mean similarity of the top-k matches
    does not exceed ``threshold`` (0.72 by default), so the planner prompt is
    left untouched on noisy retrievals.
    """
    if isinstance(task_signature, str):
        task_signature = make_task_signature(task_signature)

    query_vec = embed(task_signature.to_text())
    precedents = list(kb) if kb is not None else load_knowledge_base(kb_path)
    if not precedents or k <= 0:
        return [], 0.0

    scored = []
    for p in precedents:
        sim = cosine_similarity(query_vec, embed(p.text))
        scored.append((sim, p))
    scored.sort(key=lambda pair: pair[0], reverse=True)

    top = scored[:k]
    confidence = sum(sim for sim, _ in top) / len(top)
    if confidence <= threshold:
        return [], confidence

    for sim, p in top:
        p.similarity = sim
    return top, confidence


def build_prior_block(precedents: Sequence[Precedent]) -> str:
    if not precedents:
        return ""
    lines = [PRIOR_BLOCK_HEADER + ":"]
    lines.extend(p.as_prompt_block() for p in precedents)
    return "\n".join(lines)


def inject_precedents(
    planner_prompt: str,
    task_signature,
    k: int = DEFAULT_K,
    threshold: float = CONFIDENCE_THRESHOLD,
    kb_path: str = KNOWLEDGE_BASE_PATH,
) -> str:
    """Inject the 'Prior successful approaches' block into the planner prompt."""
    precedents, confidence = retrieve_precedent(
        task_signature, k=k, threshold=threshold, kb_path=kb_path
    )
    block = build_prior_block(precedents)
    if not block:
        return planner_prompt
    marker = f"{PRIOR_BLOCK_HEADER}:"
    if marker in planner_prompt:
        return re.sub(
            rf"{re.escape(marker)}.*?(?=\n\n|\Z)",
            block,
            planner_prompt,
            flags=re.DOTALL,
        )
    return f"{planner_prompt.rstrip()}\n\n{block}\n"
```