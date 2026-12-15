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

In addition, :class:`PrecedentAgent` is a lightweight prefetch/resolution pass
that runs *before* task execution. It looks the task's input signature up in
``knowledge/base.jsonl``; when a record is found with ``seen_count >= 3`` the
stored ``winning_approach`` is injected into the prompt as a precedent block
and exploratory steps are skipped. A ``precedent_hit`` flag is logged on every
task so the hit rate can be measured.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

logger = logging.getLogger("prefetch_agent")

MAX_INJECTED_TOKENS = 800
TOP_K = 3
EMBEDDING_WEIGHT = 0.6
JACCARD_WEIGHT = 0.4

DEFAULT_KB_PATH = os.path.join("knowledge", "base.jsonl")
PRECEDENT_MIN_SEEN = 3
MAX_PRECEDENT_TOKENS = 400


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


@dataclass
class Precedent:
    """A resolved task signature stored in ``knowledge/base.jsonl``."""

    signature: str
    winning_approach: List[str]
    seen_count: int
    params_schema: Dict[str, Any] = field(default_factory=dict)
    notes: str = ""

    def render(self) -> str:
        seq = " -> ".join(self.winning_approach)
        lines = [
            f"## Precedent (signature {self.signature[:8]}, seen {self.seen_count}×)",
            f"winning_approach: {seq}",
            "skip_exploratory: true",
        ]
        if self.params_schema:
            lines.append(f"params_schema: {_stable_json(self.params_schema)}")
        if self.notes:
            lines.append(f"notes: {self.notes}")
        return "\n".join(lines)


@dataclass
class PrecedentResult:
    block: str
    precedent: Optional[Precedent] = None
    hit: bool = False
    skip_ex