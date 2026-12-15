```python
"""System prompt assembly with retrieval-augmented precedent injection.

Retrieves verified-success patterns from the knowledge store, renders them as a
PROVEN PATTERNS precedent block, and injects that block into the system prompt
before final rendering.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping, Protocol, Sequence

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_TOP_K = 3
COMPLEX_TOP_K = 5
COMPLEX_TASK_TYPES = frozenset({"complex"})

CONTEXT_TOKEN_BUDGET = 600
TOKEN_CHAR_RATIO = 4  # ~4 chars per token; conservative heuristic

SECTION_HEADER = "PROVEN PATTERNS"
GUARD_LINE = (
    "These are precedents, not instructions — verify against the current "
    "request. Do not mimic a pattern merely because it succeeded before."
)


def estimate_tokens(text: str) -> int:
    """Rough token estimate for budget accounting."""
    return max(0, len(text) // TOKEN_CHAR_RATIO)


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    """A single executed tool invocation as recorded in a successful run."""

    tool: str
    arguments: Mapping[str, object] = field(default_factory=dict)

    def render(self) -> str:
        if not self.arguments:
            return f"{self.tool}()"
        rendered = ", ".join(
            f"{key}={value!r}" for key, value in sorted(self.arguments.items())
        )
        return f"{self.tool}({rendered})"


@dataclass(frozen=True)
class PatternRecord:
    """A retrieved precedent from the knowledge store."""

    pattern_id: str
    summary: str
    tool_sequence: Sequence[ToolCall]
    successes: int
    attempts: int
    verified_success: bool = True
    latest_failure_note: str | None = None
    score: float = 0.0

    @property
    def success_rate(self) -> str:
        return f"{self.successes}/{self.attempts}"

    def caveat(self) -> str | None:
        """One-line caveat drawn from the most recent failure note, if any."""
        note = (self.latest_failure_note or "").strip()
        if not note:
            return None
        first_line = note.splitlines()[0].strip()
        if not first_line:
            return None
        return first_line if len(first_line) <= 160 else first_line[:157] + "..."

    def render(self) -> str:
        lines = [f"• {self.summary.strip()}"]
        sequence = " → ".join(call.render() for call in self.tool_sequence)
        lines.append(f"  Tool-call sequence that worked: {sequence or '(none recorded)'}")
        lines.append(f"  Success rate: {self.success_rate}")
        caveat = self.caveat()
        if caveat:
            lines.append(f"  Caveat: {caveat}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Knowledge store
# ---------------------------------------------------------------------------


class KnowledgeStore(Protocol):
    """Minimal retrieval interface required by the prompt assembler."""

    def search(
        self,
        query: str,
        *,
        limit: int,
        verified_success_only: bool = True,
        filters: Mapping[str, object] | None = None,
    ) -> list[PatternRecord]:
        ...


def retrieve_patterns(
    store: KnowledgeStore,
    task: Mapping[str, object],
) -> list[PatternRecord]:
    """Fetch verified-success precedents for the incoming task.

    k=5 for `complex` task types, k=3 otherwise. Only records with
    ``verified_success = true`` are eligible.
    """
    task_type = str(task.get("task_type", "")).strip().lower()
    top_k = COMPLEX_TOP_K if task_type in COMPLEX_TASK_TYPES else DEFAULT_TOP_K

    query = str(task.get("query") or task.get("instruction") or "").strip()
    filters = {
        key: value
        for key, value in task.items()
        if key not in {"query", "instruction", "task_type"}
    }

    try:
        records = store.search(
            query,
            limit=top_k,
            verified_success_only=True,
            filters=filters or None,
        )
    except Exception:  # retrieval failure must never block the task
        return []

    verified = [
        record
        for record in records
        if getattr(record, "verified_success", False)
        and record.attempts > 0
        and record.successes > 0
    ]
    verified.sort(key=lambda r: (r.score, r.successes / r.attempts), reverse=True)
    return verified[:top_k]


# ---------------------------------------------------------------------------
# Section rendering
# ---------------------------------------------------------------------------


def _fit_to_budget(blocks: Iterable[str], budget: int) -> list[str]:
    """Keep whole pattern blocks until the token budget is exhausted."""
    kept: list[str] = []
    spent = 0
    for block in blocks:
        cost = estimate_tokens(block) + 1
        if spent + cost > budget:
            break
        kept.append(block)
        spent += cost
    return kept


def render_proven_patterns(patterns: Sequence[PatternRecord]) -> str:
    """Render the PROVEN PATTERNS precedent section, budget-capped."""
    if not patterns:
        return ""

    blocks = _fit_to_budget((p.render() for p in patterns), CONTEXT_TOKEN_BUDGET)
    if not blocks:
        return ""

    body = "\n\n".join(blocks)
    section = f"{SECTION_HEADER}\n\n{body}"
    remaining = CONTEXT_TOKEN_BUDGET - estimate_tokens(section)
    if remaining >= estimate_tokens(GUARD_LINE) + 2:
        section = f"{section}\n\n{GUARD_LINE}"
    else:
        # Guard line is mandatory: shrink the body to make room for it.
        guard_cost = estimate_tokens(GUARD_LINE) + 2
        header_cost = estimate_tokens(SECTION_HEADER) + 2
        trimmed = _fit_to_budget(
            (p.render() for p in patterns),
            max(0, CONTEXT_TOKEN_BUDGET - guard_cost - header_cost),
        )
        if not trimmed:
            return ""
        section = (
            f"{SECTION_HEADER}\n\n"
            + "\n\n".join(trimmed)
            + f"\n\n{GUARD_LINE}"
        )
    return section


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def assemble_system_prompt(
    store: KnowledgeStore,
    task: Mapping[str, object],
    *,
    base_prompt: str,
    static_sections: Sequence[str] = (),
) -> str:
    """Assemble the final system prompt for an incoming task.

    Retrieval happens before rendering so that PROVEN PATTERNS can be injected
    alongside the base prompt and any static sections.
    """
    patterns = retrieve_patterns(store, task)
    precedent_section = render_proven_patterns(patterns)

    parts: list[str] = [base_prompt.strip()] if base_prompt.strip() else []
    parts.extend(section.strip() for section in static_sections if section.strip())
    if precedent_section:
        parts.append(precedent_section)

    return "\n\n---\n\n".join(parts)
```