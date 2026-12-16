```python
"""Planner-side knowledge base retrieval.

Retrieves previously harvested recipes before planning and injects them into
the planner prompt as a ``PRIOR_RECIPES`` block.  Injected entry ids are
recorded on the trace as ``kb_hits``; when a trace succeeds the corresponding
entries have their ``reuse_count`` incremented.  Signatures with no match emit
a ``kb_miss`` event so the harvest job can see which signatures are uncovered.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Protocol, Sequence

logger = logging.getLogger(__name__)

PRIOR_RECIPES_HEADER = "PRIOR_RECIPES"
DEFAULT_TOP_K = 3


@dataclass
class RecipeEntry:
    """A single harvested recipe stored in the knowledge base."""

    entry_id: str
    task_signature: str
    confidence: float
    recipe: str
    reuse_count: int = 0

    def cite(self) -> str:
        """One line of the PRIOR_RECIPES block, citing id and confidence."""
        return f"[{self.entry_id}] conf={self.confidence:.2f} :: {self.recipe}"


class KnowledgeBase(Protocol):
    def query(self, task_signature: str, top_k: int) -> Sequence[RecipeEntry]:
        ...


class InMemoryKnowledgeBase:
    """Minimal signature-keyed KB used when no external store is configured."""

    def __init__(self, entries: Iterable[RecipeEntry] = ()) -> None:
        self._by_signature: Dict[str, List[RecipeEntry]] = {}
        for entry in entries:
            self.add(entry)

    def add(self, entry: RecipeEntry) -> None:
        self._by_signature.setdefault(entry.task_signature, []).append(entry)

    def query(self, task_signature: str, top_k: int) -> Sequence[RecipeEntry]:
        matches = sorted(
            self._by_signature.get(task_signature, ()),
            key=lambda e: e.confidence,
            reverse=True,
        )
        return matches[:top_k]


@dataclass
class Trace:
    trace_id: str
    task_signature: str
    kb_hits: List[str] = field(default_factory=list)
    events: List[dict] = field(default_factory=list)
    succeeded: bool = False

    def record(self, event: str, **payload) -> None:
        self.events.append({"event": event, **payload})


class RecipeRetriever:
    """Queries the KB before planning and injects matched recipes."""

    def __init__(self, kb: KnowledgeBase, top_k: int = DEFAULT_TOP_K) -> None:
        self.kb = kb
        self.top_k = top_k

    # -- retrieval ---------------------------------------------------------

    def retrieve(self, task_signature: str, top_k: int = DEFAULT_TOP_K) -> List[RecipeEntry]:
        """Query the KB for recipes matching ``task_signature``.

        Logs ``kb_hits`` on the trace when entries match, otherwise emits a
        ``kb_miss`` event carrying the task_signature.
        """
        matches = list(self.kb.query(task_signature, top_k))
        trace = Trace(trace_id=task_signature, task_signature=task_signature)

        if not matches:
            trace.record("kb_miss", task_signature=task_signature)
            logger.info("kb_miss %s", task_signature)
            return []

        trace.kb_hits = [entry.entry_id for entry in matches]
        trace.record("kb_hits", entry_ids=trace.kb_hits)
        return matches

    # -- prompt injection --------------------------------------------------

    def build_prior_recipes_block(self, entries: Sequence[RecipeEntry]) -> str:
        if not entries:
            return ""
        lines = [PRIOR_RECIPES_HEADER]
        lines.extend(entry.cite() for entry in entries)
        return "\n".join(lines)

    def plan(self, prompt: str, task_signature: str, top_k: int = DEFAULT_TOP_K) -> str:
        """Inject prior recipes into the planner prompt before planning."""
        entries = self.retrieve(task_signature, top_k=top_k)
        block = self.build_prior_recipes_block(entries)
        if block:
            prompt = f"{block}\n\n{prompt}"
        return prompt

    # -- trace completion --------------------------------------------------

    def mark_trace_succeeded(self, trace: Trace) -> None:
        """Increment ``reuse_count`` on every entry injected into this trace."""
        trace.succeeded = True
        for entry_id in trace.kb_hits:
            entry = self._entry_by_id(entry_id)
            if entry is None:
                continue
            entry.reuse_count += 1

    def _entry_by_id(self, entry_id: str) -> Optional[RecipeEntry]:
        finder = getattr(self.kb, "get", None)
        if callable(finder):
            return finder(entry_id)
        return None
```