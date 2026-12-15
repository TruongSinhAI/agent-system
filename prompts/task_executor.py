```python
"""Task execution prompt builder with knowledge-store integration.

Before each task the builder retrieves up to `k` matching patterns from the
KnowledgeStore and injects them into the prompt as a "Relevant prior
experience" block. After the task completes, the resulting task_signature and
outcome are emitted back to the KnowledgeStore so that hit_count and
confidence remain current.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Prompt fragments
# --------------------------------------------------------------------------

CONTEXT_HEADER = "## Relevant prior experience\n"
CONTEXT_EMPTY = "## Relevant prior experience\n(none recorded)"
DEVIATION_INSTRUCTION = (
    "If a listed pattern applies, follow it; otherwise proceed normally and "
    "note any deviation."
)

RETRIEVAL_K = 3


# --------------------------------------------------------------------------
# Knowledge store contracts
# --------------------------------------------------------------------------

@dataclass
class PatternMatch:
    """A single pattern returned by KnowledgeStore.retrieve()."""

    pattern_summary: str
    confidence: float = 0.0
    hit_count: int = 0

    def render(self) -> str:
        return (
            f"- [confidence {self.confidence:.2f}, used {self.hit_count}x] "
            f"{self.pattern_summary}"
        )

    @classmethod
    def coerce(cls, value: Any) -> "PatternMatch":
        if isinstance(value, PatternMatch):
            return value
        if isinstance(value, Mapping):
            return cls(
                pattern_summary=str(
                    value.get("pattern_summary")
                    or value.get("summary")
                    or value.get("pattern")
                    or ""
                ),
                confidence=float(value.get("confidence", 0.0)),
                hit_count=int(value.get("hit_count", value.get("used", 0))),
            )
        return cls(pattern_summary=str(value))


class KnowledgeStore:
    """Minimal in-memory knowledge store.

    Replace with the production implementation; the prompt builder only relies
    on `retrieve()` and `record_outcome()`.
    """

    def __init__(self) -> None:
        self._patterns: dict[str, PatternMatch] = {}

    def remember(self, task_signature: str, pattern_summary: str,
                 confidence: float = 0.5, hit_count: int = 0) -> None:
        self._patterns[task_signature] = PatternMatch(
            pattern_summary=pattern_summary,
            confidence=confidence,
            hit_count=hit_count,
        )

    def retrieve(self, task_signature: str, k: int = RETRIEVAL_K) -> List[PatternMatch]:
        matches = [
            p for sig, p in self._patterns.items()
            if _signature_distance(sig, task_signature)
        ]
        matches.sort(key=lambda m: (m.confidence, m.hit_count), reverse=True)
        return matches[: max(0, k)]

    def record_outcome(self, task_signature: str, outcome: str,
                       note: str = "") -> None:
        existing = self._patterns.get(task_signature)
        if existing is None:
            self._patterns[task_signature] = PatternMatch(
                pattern_summary=note or f"{task_signature}: {outcome}",
                confidence=0.5,
                hit_count=1,
            )
            return
        existing.hit_count += 1
        if outcome in {"success", "ok", "pass"}:
            existing.confidence = min(1.0, existing.confidence + 0.05)
        elif outcome in {"failure", "error", "fail"}:
            existing.confidence = max(0.0, existing.confidence - 0.05)


def _signature_distance(a: str, b: str) -> bool:
    """Cheap similarity test; swap for a real matcher when available."""
    a_tokens, b_tokens = set(a.split()), set(b.split())
    if not a_tokens or not b_tokens:
        return False
    return bool(a_tokens & b_tokens)


# --------------------------------------------------------------------------
# Context block rendering
# --------------------------------------------------------------------------

def render_context_block(
    context_snippets: Optional[Iterable[Any]] = None,
) -> str:
    """Render the '## Relevant prior experience' block.

    Each match becomes '- [confidence 0.85, used 12x] <pattern summary>'.
    When no matches exist the block reads '(none recorded)'.
    """
    matches = [PatternMatch.coerce(s) for s in (context_snippets or [])]
    matches = [m for m in matches if m.pattern_summary]
    if not matches:
        return CONTEXT_EMPTY
    lines = [m.render() for m in matches]
    return CONTEXT_HEADER + "\n".join(lines)


# --------------------------------------------------------------------------
# Prompt builder
# --------------------------------------------------------------------------

def build_task_prompt(
    task_body: str,
    task_signature: str = "",
    context_snippets: Optional[Sequence[Any]] = None,
) -> str:
    """Assemble the prompt for a single task.

    `context_snippets` may contain PatternMatch objects, mappings, or plain
    strings; each is normalised before rendering.
    """
    if context_snippets is None and task_signature:
        context_snippets = DEFAULT_STORE.retrieve(task_signature, k=RETRIEVAL_K)

    parts = [
        task_body.strip(),
        render_context_block(context_snippets),
        DEVIATION_INSTRUCTION,
    ]
    return "\n\n".join(p for p in parts if p)


# --------------------------------------------------------------------------
# Task execution
# --------------------------------------------------------------------------

@dataclass
class TaskRun:
    task_signature: str
    task_body: str
    prompt: str = ""
    outcome: str = ""
    deviation_note: str = ""
    context_used: int = field(default=0)


DEFAULT_STORE = KnowledgeStore()


def execute_task(
    task_signature: str,
    task_body: str,
    runner: Callable[[str], Any],
    store: Optional[KnowledgeStore] = None,
    k: int = RETRIEVAL_K,
) -> TaskRun:
    """Retrieve prior experience, build the prompt, run the task, record it."""
    store = store or DEFAULT_STORE

    matches = store.retrieve(task_signature, k=k