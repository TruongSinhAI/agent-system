```python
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
        return f"{self.tool}({render