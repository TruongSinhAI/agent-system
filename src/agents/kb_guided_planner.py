```python
"""KB-guided planner agent.

Before a task is executed, the planner queries the knowledge base for the
top-3 task signatures that best match the incoming task description and
injects them into the system prompt as a `prior_art` block (tools used,
params, known pitfalls, average duration).

Every retrieval is recorded, together with whether the task subsequently
needed retries.  That outcome is fed back onto the originating KB entry as
`attribution`, so the KB learns which prior art actually helped.

Exposed on the main run command as `--planner kb`.  It becomes the default
planner once the KB exceeds 50 entries.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KB_AUTO_ENABLE_THRESHOLD = 50
PRIOR_ART_TOP_K = 3


# --------------------------------------------------------------------------
# Knowledge base
# --------------------------------------------------------------------------


@dataclass
class KBEntry:
    task_signature: str
    tools: List[str] = field(default_factory=list)
    params: Dict[str, Any] = field(default_factory=dict)
    pitfalls: List[str] = field(default_factory=list)
    avg_duration: float = 0.0
    attribution: Dict[str, Any] = field(default_factory=dict)

    def to_prior_art(self) -> Dict[str, Any]:
        return {
            "task_signature": self.task_signature,
            "tools": list(self.tools),
            "params": dict(self.params),
            "known_pitfalls": list(self.pitfalls),
            "avg_duration": round(float(self.avg_duration), 3),
        }


class KnowledgeBase:
    """Minimal in-memory KB with a token-overlap signature matcher."""

    def __init__(self, entries: Optional[Iterable[KBEntry]] = None) -> None:
        self._entries: List[KBEntry] = list(entries or [])

    def __len__(self) -> int:
        return len(self._entries)

    def add(self, entry: KBEntry) -> None:
        self._entries.append(entry)

    def entries(self) -> List[KBEntry]:
        return list(self._entries)

    def search(self, query: str, k: int = PRIOR_ART_TOP_K) -> List[Tuple[KBEntry, float]]:
        q_tokens = _tokenize(query)
        scored: List[Tuple[KBEntry, float]] = []
        for entry in self._entries:
            e_tokens = _tokenize(entry.task_signature)
            score = _overlap(q_tokens, e_tokens)
            if score > 0:
                scored.append((entry, score))
        scored.sort(key=lambda pair: (-pair[1], pair[0].task_signature))
        return scored[:k]

    def record_attribution(
        self,
        entry: KBEntry,
        retrieved: bool,
        retries: int,
        duration: float,
    ) -> None:
        att = entry.attribution
        att["retrievals"] = int(att.get("retrievals", 0)) + (1 if retrieved else 0)
        att["retries_total"] = int(att.get("retries_total", 0)) + retries
        att["retried_runs"] = int(att.get("retried_runs", 0)) + (1 if retries else 0)
        att["last_duration"] = round(float(duration), 3)
        att["helpful"] = bool(retrieved and retries == 0)
        # Rolling average duration over attributed runs.
        n = max(1, int(att["retrievals"]))
        entry.avg_duration = (entry.avg_duration * (n - 1) + duration) / n


def _tokenize(text: str) -> set:
    return {t for t in "".join(c.lower() if c.isalnum() else " " for c in text).split() if len(t) > 2}


def _overlap(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# --------------------------------------------------------------------------
# Planner
# --------------------------------------------------------------------------


@dataclass
class Retrieval:
    entry: KBEntry
    score: float
    injected: bool


class KBPlanner:
    """Planner that injects top-k prior art into the system prompt."""

    name = "kb"

    def __init__(self, kb: KnowledgeBase, top_k: int = PRIOR_ART_TOP_K) -> None:
        self.kb = kb
        self.top_k = top_k
        self.last_retrievals: List[Retrieval] = []

    # -- prompt construction ------------------------------------------------

    def plan(self, task: str, base_system_prompt: str = "") -> str:
        matches = self.kb.search(task, self.top_k)
        self.last_retrievals = [
            Retrieval(entry=e, score=s, injected=True) for e, s in matches
        ]
        block = self._render_prior_art([e for e, _ in matches])
        return f"{base_system_prompt}\n\n{block}".strip()

    def _render_prior_art(self, entries: Sequence[KBEntry]) -> str:
        if not entries:
            return "prior_art: (no matching KB entries)"
        payload = {"prior_art": [e.to_prior_art() for e in entries]}
        return "prior_art:\n" + json.dumps(payload["prior_art"], indent=2, sort_keys=True)

    # -- feedback -----------------------------------------------------------

    def feedback(self, retries: int, duration: float) -> None:
        for r in self.last_retrievals:
            self.kb.record_attribution(r.entry, retrieved=r.injected, retries=retries, duration=duration)
        self.last_retrievals = []


def plan_with_kb(
    kb: KnowledgeBase,
    task: str,
    base_system_prompt: str = "",
    retries: int = 0,
    duration: float = 0.0,
) -> str:
    planner = KBPlanner(kb)
    prompt = planner.plan(task, base_system_prompt)
    planner.feedback(retries, duration)
    return prompt


# --------------------------------------------------------------------------
# CLI wiring
# --------------------------------------------------------------------------


def resolve_planner(name: Optional[str], kb: KnowledgeBase) -> str:
    """Return the effective planner name for a run."""
    if name:
        return name
    return "kb" if len(kb) > KB_AUTO_ENABLE_THRESHOLD else "baseline"


def add_planner_arg(parser: Any) -> None:
    parser.add_argument(
        "--planner",
        choices=["kb", "baseline"],
        default=None,
        help=(
            "Planner strategy. 'kb' injects top-3 KB task signatures as prior_art. "
            f"Defaults to 'kb' once the KB exceeds {KB_AUTO_ENABLE_THRESHOLD} entries."
        ),
    )
```