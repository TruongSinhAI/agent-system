```python
"""PrefetchAgent — retrieves proven recipes from the KB and injects them into the planner prompt.

On each incoming task the agent:

1. Embeds the task description and computes a hybrid similarity against stored
   KB records: cosine similarity over embeddings combined with a Jaccard index
   over the recorded ``tool_sequence``.
2. Takes the top-3 nearest neighbours by that hybrid score.
3. Renders their canonical ``params_schema`` and ``tool_sequence`` into a
   "proven recipe" block appended to the planner's system prompt.
4. Caps the injected block at 800 tokens (tiktoken, with a character-based
   fallback when tiktoken is unavailable).
5. Sets a ``prefetch_hit`` flag on the trace when the planner's actual tool
   sequence matches one of the injected recipes exactly.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

logger = logging.getLogger("prefetch_agent")

MAX_INJECTED_TOKENS = 800
TOP_K = 3
EMBEDDING_WEIGHT = 0.6
JACCARD_WEIGHT = 0.4


# --------------------------------------------------------------------------- #
# Ports
# --------------------------------------------------------------------------- #


class KB(Protocol):
    """Minimal knowledge-base surface required by :class:`PrefetchAgent`."""

    def search(self, query: str, limit: int) -> Sequence[Dict[str, Any]]: ...


class Embedder(Protocol):
    def embed(self, text: str) -> Sequence[float]: ...


class Planner(Protocol):
    def plan(self, system_prompt: str, task: str) -> List[str]: ...


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _count_tokens(text: str) -> int:
    try:  # tiktoken is optional
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except Exception:
        return max(1, len(text) // 4)


def _truncate_to_tokens(text: str, limit: int) -> str:
    if _count_tokens(text) <= limit:
        return text
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        return enc.decode(enc.encode(text)[:limit])
    except Exception:
        approx_chars = max(1, limit * 4)
        return text[:approx_chars].rstrip() + " …[truncated]"


# --------------------------------------------------------------------------- #
# Result types
# --------------------------------------------------------------------------- #


@dataclass
class Recipe:
    task_hash: str
    params_schema: Dict[str, Any]
    tool_sequence: List[str]
    score: float

    def render(self) -> str:
        seq = " -> ".join(self.tool_sequence)
        schema = _stable_json(self.params_schema)
        return f"- recipe {self.task_hash[:8]} (score {self.score:.2f}): {seq}\n  params_schema: {schema}"


@dataclass
class PrefetchResult:
    block: str
    recipes: List[Recipe] = field(default_factory=list)
    tokens: int = 0
    truncated: bool = False

    @property
    def empty(self) -> bool:
        return not self.block.strip()


# --------------------------------------------------------------------------- #
# Agent
# --------------------------------------------------------------------------- #


class PrefetchAgent:
    """Injects top-3 KB neighbours as a proven-recipe block in the planner prompt."""

    def __init__(
        self,
        kb: KB,
        embedder: Embedder,
        max_tokens: int = MAX_INJECTED_TOKENS,
        top_k: int = TOP_K,
        embedding_weight: float = EMBEDDING_WEIGHT,
        jaccard_weight: float = JACCARD_WEIGHT,
    ) -> None:
        self.kb = kb
        self.embedder = embedder
        self.max_tokens = max_tokens
        self.top_k = top_k
        self.embedding_weight = embedding_weight
        self.jaccard_weight = jaccard_weight

    # -- retrieval --------------------------------------------------------- #

    def retrieve(self, task: str) -> List[Recipe]:
        query_vec = list(self.embedder.embed(task))
        candidates = self.kb.search(task, limit=max(self.top_k * 5, 20))

        scored: List[Recipe] = []
        for rec in candidates:
            seq = list(rec.get("tool_sequence") or [])
            emb = list(rec.get("embedding") or [])
            emb_sim = _cosine(query_vec, emb)
            jac = _jaccard(seq, _infer_sequence_from_task(task))
            score = self.embedding_weight * emb_sim + self.jaccard_weight * jac
            scored.append(
                Recipe(
                    task_hash=str(rec.get("task_hash") or _hash(task)),
                    params_schema=dict(rec.get("params_schema") or {}),
                    tool_sequence=seq,
                    score=score,
                )
            )

        scored.sort(key=lambda r: r.score, reverse=True)
        return scored[: self.top_k]

    # -- prompt injection -------------------------------------------------- #

    def build_block(self, recipes: Sequence[Recipe]) -> PrefetchResult:
        if not recipes:
            return PrefetchResult(block="")

        header = "## Proven recipe (from KB, top-%d nearest)\n" % len(recipes)
        body = "\n".join(r.render() for r in recipes)
        full = header + body + "\n"

        tokens = _count_tokens(full)
        truncated = tokens > self.max_tokens
        if truncated:
            full = _truncate_to_tokens(full, self.max_tokens)
            tokens = _count_tokens(full)

        return PrefetchResult(block=full, recipes=list(recipes), tokens=tokens, truncated=truncated)

    # -- hit detection ----------------------------------------------------- #

    @staticmethod
    def is_hit(actual: Sequence[str], recipes: Sequence[Recipe]) -> bool:
        actual_seq = [str(t) for t in actual]
        return any(list(r.tool_sequence) == actual_seq for r in recipes)

    # -- entry point ------------------------------------------------------- #

    def run(self, planner: Planner, task: str, base_system_prompt: str = "") -> Dict[str, Any]:
        recipes = self.retrieve(task)
        result = self.build_block(recipes)

        system_prompt = base_system_prompt
        if not result.empty:
            system_prompt = (base_system_prompt.rstrip() + "\n\n" if base_system_prompt else "") + result.block

        actual = list(planner.plan(system_prompt, task))
        hit = self.is_hit(actual, result.recipes)

        logger.info(
            "prefetch prefetch_hit=%s recipes=%d tokens=%d truncated=%s",
            hit,
            len(result.recipes),
            result.tokens,
            result.truncated,
        )

        return {
            "system_prompt": system_prompt,
            "tool_sequence": actual,
            "prefetch_hit": hit,
            "recipes": [r.task_hash for r in result.recipes],
            "injected_tokens": result.tokens,
            "truncated": result.truncated,
        }


# --------------------------------------------------------------------------- #
# Utilities
# --------------------------------------------------------------------------- #


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _stable_json(obj: Any) -> str:
    import json

    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _infer_sequence_from_task(task: str) -> List[str]:
    """Cheap heuristic used only for the Jaccard term when the query has no tools."""
    lowered = task.lower()
    seq: List[str] = []
    if "search" in lowered:
        seq.append("search")
    if "read" in lowered or "fetch" in lowered:
        seq.append("read")
    if "write" in lowered or "edit" in lowered:
        seq.append("write")
    if "run" in lowered or "exec"