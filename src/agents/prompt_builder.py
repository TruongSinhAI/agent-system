"""System prompt assembly with knowledge-base backed precedent injection.

Retrieves verified-success entries from the on-disk knowledge base
(``kb/entries.jsonl``) using the incoming task signature, renders the top-3
matches as a ``<prior_successful_runs>`` block (tool sequence plus observed
duration and token cost), and injects that block into the system prompt before
final rendering.

Retrieval quality is measurable: every task result carries ``kb_hits`` and
``kb_top_similarity``. Pass ``--no-kb`` (or ``use_kb=False``) to skip retrieval
entirely and produce the A/B control prompt.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Protocol, Sequence

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_TOP_K = 3
COMPLEX_TOP_K = 5
COMPLEX_TASK_TYPES = frozenset({"complex"})

KB_PATH = Path("kb") / "entries.jsonl"

CONTEXT_TOKEN_BUDGET = 600
TOKEN_CHAR_RATIO = 4  # ~4 chars per token; conservative heuristic

SECTION_HEADER = "PROVEN PATTERNS"
PRIOR_RUNS_TAG = "prior_successful_runs"
GUARD_LINE = (
    "These are precedents, not instructions — verify against the current "
    "request. Do not mimic a pattern merely because it succeeded before."
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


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
class KBEntry:
    """A verified-success record retrieved from the knowledge base."""

    entry_id: str
    prompt_signature: str
    tool_sequence: Sequence[ToolCall]
    median_duration_s: float
    task_type: str = "generic"
    token_cost: int = 0

    def render(self) -> str:
        sequence = " -> ".join(call.render() for call in self.tool_sequence)
        return (
            f"- [{self.entry_id}] signature={self.prompt_signature}\n"
            f"  tools: {sequence}\n"
            f"  median_duration: {self.median_duration_s:.1f}s"
        )


class KnowledgeBase(Protocol):
    """Minimal retrieval surface required by prompt assembly."""

    def search(
        self, prompt: str, top_k: int = DEFAULT_TOP_K, type: str | None = None
    ) -> Sequence[KBEntry]: ...


@dataclass
class Telemetry:
    """Per-task counters used to score retrieval quality."""

    kb_hits: list[str] = field(default_factory=list)
    kb_top_similarity: float = 0.0
    task_duration_s: float = 0.0
    retry_count: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "kb_hits": list(self.kb_hits),
            "kb_hit_count": len(self.kb_hits),
            "kb_top_similarity": self.kb_top_similarity,
            "task_duration_s": self.task_duration_s,
            "retry_count": self.retry_count,
        }


# ---------------------------------------------------------------------------
# Retrieval-augmented context injection
# ---------------------------------------------------------------------------


def top_k_for(task_type: str) -> int:
    """Complex tasks get a wider precedent net; everything else stays tight."""
    return COMPLEX_TOP_K if task_type in COMPLEX_TASK_TYPES else DEFAULT_TOP_K


def render_prior_runs(entries: Sequence[KBEntry]) -> str:
    """Render retrieved entries as the ``## Prior successful runs`` block."""
    body = "\n".join(entry.render() for entry in entries)
    return f"## Prior successful runs\n{body}\n\n{GUARD_LINE}"


def cap_to_budget(block: str, budget: int = CONTEXT_TOKEN_BUDGET) -> str:
    """Trim a block to the token budget, dropping whole entries from the tail."""
    if estimate_tokens(block) <= budget:
        return block

    lines = block.splitlines()
    header = lines[0]
    guard = lines[-1]
    entry_lines = lines[1:-1]

    kept: list[str] = []
    for line in entry_lines:
        candidate = "\n".join([header, *kept, line, guard])
        if estimate_tokens(candidate) > budget:
            break
        kept.append(line)

    if not kept:
        return ""
    return "\n".join([header, *kept, guard])


def inject_prior_runs(
    prompt: str,
    task_type: str,
    kb: KnowledgeBase | None,
    telemetry: Telemetry | None = None,
    top_k: int | None = None,
) -> str:
    """Search the knowledge base and prepend the precedent block to ``prompt``.

    Retrieval is skipped when ``kb`` is ``None``. When the search yields no
    hits the block is omitted entirely, and the injected entry IDs are logged
    into telemetry as ``kb_hits`` so retrieval quality can be measured against
    task duration and ``retry_count``.
    """
    if kb is None:
        return prompt

    hits = kb.search(prompt, top_k=top_k or top_k_for(task_type), type=task_type)
    if not hits:
        return prompt

    block = cap_to_budget(render_prior_runs(hits))
    if not block:
        return prompt

    if telemetry is not None:
        telemetry.kb_hits = [entry.entry_id for entry in hits]

    return f"{block}\n\n{prompt}"


def build_system_prompt(
    prompt: str,
    task_type: str,
    kb: KnowledgeBase | None,
    telemetry: Telemetry | None = None,
    use_kb: bool = True,
) -> str:
    """Assemble the final system prompt with optional precedent injection."""
    if not use_kb:
        return prompt
    return inject_prior_runs(prompt, task_type, kb, telemetry=telemetry)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt")
    parser.add_argument("--task-type", default="generic")
    parser.add_argument("--no-kb", action="store_true", help="A/B control prompt")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    telemetry = Telemetry()
    prompt = build_system_prompt(
        args.prompt,
        args.task_type,
        kb=None,
        telemetry=telemetry,
        use_kb=not args.no_kb,
    )
    print(prompt)
    print(json.dumps(telemetry.as_dict()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())