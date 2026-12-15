"""Task planner with knowledge-base retrieval.

Before a task is executed we run a retrieval step: the task description is
embedded and used to query `kb_entries` with `search(query, k=3)`, keeping only
hits whose confidence is >= 0.6.  The surviving hits are injected into the
planner prompt inside a `<prior_knowledge>` block (each annotated with its entry
id and confidence), the ids that were actually retrieved are written to the task
record as `retrieved_entry_ids` so retrieval quality can be scored later, and
`touch(id)` is called on every retrieved entry to keep its recency stats fresh.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Sequence

RETRIEVAL_K = 3
MIN_CONFIDENCE = 0.6


@dataclass
class KBEntry:
    id: str
    text: str
    confidence: float


@dataclass
class TaskRecord:
    id: str
    description: str
    retrieved_entry_ids: List[str] = field(default_factory=list)


class TaskPlanner:
    def __init__(self, embedder: Any, kb_entries: Any, task_store: Any) -> None:
        self.embedder = embedder
        self.kb_entries = kb_entries
        self.task_store = task_store

    # ------------------------------------------------------------------
    # retrieval
    # ------------------------------------------------------------------
    def retrieve(self, task_description: str) -> Sequence[KBEntry]:
        """Embed the task description and query the knowledge base."""
        query = self.embedder.embed(task_description)
        hits = self.kb_entries.search(query, k=RETRIEVAL_K)
        return [hit for hit in hits if hit.confidence >= MIN_CONFIDENCE]

    @staticmethod
    def render_prior_knowledge(hits: Sequence[KBEntry]) -> str:
        """Render retrieved hits as a `<prior_knowledge>` prompt block."""
        if not hits:
            return ""
        lines = ["<prior_knowledge>"]
        for hit in hits:
            lines.append(f'  <entry id="{hit.id}" confidence="{hit.confidence:.2f}">')
            lines.append(f"    {hit.text}")
            lines.append("  </entry>")
        lines.append("</prior_knowledge>")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # planning
    # ------------------------------------------------------------------
    def plan(self, task_description: str) -> dict:
        # 1. retrieval step, before any task execution
        hits = self.retrieve(task_description)

        # 2. record what was retrieved so retrieval quality can be scored
        record = self.task_store.create_task(task_description)
        record.retrieved_entry_ids = [hit.id for hit in hits]
        self.task_store.update(record)

        # 3. touch every retrieved entry
        for hit in hits:
            self.kb_entries.touch(hit.id)

        # 4. inject the hits into the planner prompt
        prior_knowledge = self.render_prior_knowledge(hits)
        prompt = "\n\n".join(
            part
            for part in (
                prior_knowledge,
                f"<task>\n{task_description}\n</task>",
                "Produce a step-by-step plan for the task above.",
            )
            if part
        )

        return {
            "task_record": record,
            "prompt": prompt,
            "retrieved_entry_ids": record.retrieved_entry_ids,
        }