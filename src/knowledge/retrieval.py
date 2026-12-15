```python
"""Retrieval-augmented task planning.

Before a request is turned into an execution plan, we:

  1. embed the incoming request,
  2. fetch the top-k (default 3) knowledge entries for the request's
     ``task_type`` with a similarity score >= ``min_score`` (default 0.75),
  3. inject them into the planner prompt under a
     ``## Prior successful approaches`` section (capped at 400 tokens),
  4. record which ``entry_id`` values influenced each generated task so that
     ``used_count`` can be incremented when the task completes.

Step 4 closes the feedback loop between retrieval and usefulness: entries that
never get cited stop being retrieved, entries that do get cited rise in
ranking.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Protocol, Sequence

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

DEFAULT_TOP_K = 3
DEFAULT_MIN_SCORE = 0.75
DEFAULT_MAX_CONTEXT_TOKENS = 400

SECTION_HEADER = "## Prior successful approaches"
SECTION_INSTRUCTION = (
    "Use the approaches above only as prior art. If an approach informed a "
    "task, list its entry_id in that task's `source_entries` field."
)
EMPTY_SECTION_BODY = "(no prior approaches matched this request)"

ENTRY_ID_PATTERN = re.compile(r"^\[kb:(?P<id>[A-Za-z0-9_.\-]+)\]")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KnowledgeEntry:
    """A single reusable piece of planning knowledge."""

    entry_id: str
    task_type: str
    reusable_pattern: str
    one_line_lesson: str
    used_count: int = 0
    embedding: Sequence[float] | None = None


@dataclass
class Task:
    """A unit of work produced by the planner."""

    task_id: str
    title: str
    detail: str = ""
    task_type: str = ""
    source_entries: list[str