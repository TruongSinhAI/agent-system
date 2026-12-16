```python
"""Retrieval-augmented prompt assembly.

Before a task prompt is composed, we look up the knowledge base for prior
successes matching the task's intent_signature and task_type, rank them by
(use_count * confidence), and inject a compact PRIOR SUCCESS block into the
prompt. Injected entry IDs are logged into the trace as `kb_refs` so reuse
can be measured, and `kb_hit_rate` is reported in the daily metrics summary.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

KB_LOOKUP_TOKEN_BUDGET = 400          # hard cap on the PRIOR SUCCESS block
KB_TOP_K = 3                          # number of entries pulled per lookup
FOOTER_INSTRUCTION = (
    "If deviating from the prior sequence, state why in one line."
)


@dataclass(frozen=True)
class KBEntry:
    entry_id: str
    intent_signature: str
    task_type: str
    tool_sequence: Sequence[str]
    key_params: Mapping[str, Any]
    avg_cost: float
    use_count: int
    confidence: float

    @property
    def score(self) -> float:
        return self.use_count * self.confidence


@dataclass
class Trace:
    kb_refs: list[str] = field(default_factory=list)

    def record_kb_refs(self, entry_ids: Iterable[str]) -> None:
        self.kb_refs.extend(entry_ids)


def kb_lookup(
    kb: Sequence[KBEntry],
    intent_signature: str,
    task_type: str,
    *,
    top_k: int = KB_TOP_K,
) -> list[KBEntry]:
    """Return the top-k KB entries for (intent_signature, task_type).

    Ranking key is (use_count * confidence), descending.
    """
    matches = [
        e
        for e in kb
        if e.intent_signature == intent_signature and e.task_type == task_type
    ]
    matches.sort(key=lambda e: e.score, reverse=True)
    return matches[:top_k]


def _render_entry(entry: KBEntry) -> str:
    params = ", ".join(f"{k}={v!r}" for k, v in entry.key_params.items())
    return (
        f"- [{entry.entry_id}] tools: {' -> '.join(entry.tool_sequence)}"
        f"{f'; params: {params}' if params else ''}"
        f"; avg_cost: {entry.avg_cost:.4f}"
    )


def build_prior_success_block(entries: Sequence[KBEntry]) -> str:
    """Render the PRIOR SUCCESS block, capped at 400 tokens."""
    if not entries:
        return ""
    lines = ["PRIOR SUCCESS"] + [_render_entry(e) for e in entries]
    block = "\n".join(lines)
    # Cheap token proxy: ~4 chars/token. Trim whole entries until under cap.
    max_chars = KB_LOOKUP_TOKEN_BUDGET * 4
    while len(block) > max_chars and len(entries) > 1:
        entries = entries[:-1]
        block = "\n".join(["PRIOR SUCCESS"] + [_render_entry(e) for e in entries])
    if len(block) > max_chars:
        block = block[:max_chars].rstrip() + " ..."
    return block


def compose_task_prompt(
    kb: Sequence[KBEntry],
    *,
    intent_signature: str,
    task_type: str,
    base_prompt: str,
    trace: Trace | None = None,
) -> str:
    """Assemble the task prompt with retrieval-augmented prior context."""
    entries = kb_lookup(kb, intent_signature, task_type)
    if trace is not None:
        trace.record_kb_refs([e.entry_id for e in entries])

    block = build_prior_success_block(entries)
    parts = [base_prompt.strip()]
    if block:
        parts.append(block)
    parts.append(FOOTER_INSTRUCTION)
    return "\n\n".join(parts)


# --- daily metrics summary -------------------------------------------------

def kb_hit_rate(traces: Iterable[Trace]) -> float:
    """Fraction of composed prompts that received at least one KB entry."""
    traces = list(traces)
    if not traces:
        return 0.0
    return sum(1 for t in traces if t.kb_refs) / len(traces)


def daily_metrics_summary(traces: Iterable[Trace]) -> dict[str, Any]:
    traces = list(traces)
    return {
        "date": _dt.date.today().isoformat(),
        "prompts_composed": len(traces),
        "kb_hit_rate": kb_hit_rate(traces),
        "kb_refs_total": sum(len(t.kb_refs) for t in traces),
    }
```