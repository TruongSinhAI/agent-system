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

Retrieval is also wired into the task *pre-flight* path (see
``preflight_task``): immediately before a task executes we look the knowledge
base up by ``(task_type, input_signature)``.  When a ``pattern:`` entry matches
with confidence above ``PREFLIGHT_MIN_CONFIDENCE`` we inject a
``suggested_tool_sequence`` block into the task prompt and stamp the task trace
with ``kb_hit: true`` plus the entry key.  Write-back happens through
``KnowledgeBase.record_success`` / ``KnowledgeBase.record_correction``: a
completed task increments ``occurrences``, a retry or fallback increments
``corrections``, and an entry's ranking confidence is derived as
``occurrences / (occurrences + corrections)`` so that repeatedly-corrected
patterns sink on their own.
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

# Pre-flight retrieval.
PREFLIGHT_MIN_CONFIDENCE = 0.6
SUGGESTED_SEQUENCE_HEADER = "suggested_tool_sequence"

# Write-back counters.
OCCURRENCES_FIELD = "occurrences"
CORRECTIONS_FIELD = "corrections"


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
    source_entries: list[str] = field(default_factory=list)
    input_signature: str = ""
    prompt: str = ""
    kb_hit: bool = False
    kb_key: str | None = None
    trace: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        """Knowledge-base lookup key: task type plus input signature."""
        return f"{self.task_type}:{self.input_signature}"


@dataclass
class TaskTrace:
    """Append-only record of what influenced a task and how it ended."""

    task_id: str
    kb_hit: bool = False
    kb_key: str | None = None
    attempts: int = 1
    retried: bool = False
    fell_back: bool = False
    succeeded: bool = False


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------


class KnowledgeBase:
    """In-memory knowledge base with confidence-decaying ranking.

    Ranking confidence for an entry is::

        confidence = occurrences / (occurrences + corrections)

    so an entry that keeps needing retries or fallbacks decays toward 0 while
    a clean record of successes climbs toward 1.
    """

    def __init__(self, entries: Iterable[KnowledgeEntry] = ()) -> None:
        self._entries: dict[str, KnowledgeEntry] = {}
        self._occurrences: dict[str, int] = {}
        self._corrections: dict[str, int] = {}
        for entry in entries:
            self.add(entry)

    # -- mutation ---------------------------------------------------------

    def add(self, entry: KnowledgeEntry) -> None:
        self._entries[entry.entry_id] = entry

    def get(self, entry_id: str) -> KnowledgeEntry | None:
        return self._entries.get(entry_id)

    def confidence(self, entry_id: str) -> float:
        occ = self._occurrences.get(entry_id, 0)
        cor = self._corrections.get(entry_id, 0)
        total = occ + cor
        if total == 0:
            return 0.0
        return occ / total

    # -- write-back hooks -------------------------------------------------

    def record_success(self, entry_id: str) -> int:
        """Increment the occurrence counter after a task succeeds."""
        occ = self._occurrences.get(entry_id, 0) + 1
        self._occurrences[entry_id] = occ
        entry = self._entries.get(entry_id)
        if entry is not None:
            self._entries[entry_id] = KnowledgeEntry(
                entry_id=entry.entry_id,
                task_type=entry.task_type,
                reusable_pattern=entry.reusable_pattern,
                one_line_lesson=entry.one_line_lesson,
                used_count=entry.used_count + 1,
                embedding=entry.embedding,
            )
        logger.debug("kb write-back: %s occurrences=%d", entry_id, occ)
        return occ

    def record_correction(self, entry_id: str) -> int:
        """Increment the corrections counter after a retry or fallback."""
        cor = self._corrections.get(entry_id, 0) + 1
        self._corrections[entry_id] = cor
        logger.debug("kb write-back: %s corrections=%d", entry_id, cor)
        return cor

    # -- retrieval --------------------------------------------------------

    def query(
        self,
        task_type: str,
        input_signature: str,
        min_confidence: float = PREFLIGHT_MIN_CONFIDENCE,
    ) -> KnowledgeEntry | None:
        """Return the best ``pattern:`` entry for a key, if confident enough."""
        key = f"{task_type}:{input_signature}"
        best: KnowledgeEntry | None = None
        best_score = min_confidence
        for entry_id, entry in self._entries.items():
            if entry.task_type != task_type:
                continue
            if not entry.reusable_pattern.startswith("pattern:"):
                continue
            if not key.endswith(entry_id):
                continue
            score = self.confidence(entry_id)
            if score > best_score:
                best, best_score = entry, score
        return best


# ---------------------------------------------------------------------------
# Pre-flight wiring
# ---------------------------------------------------------------------------


def render_suggested_tool_sequence(entry: KnowledgeEntry) -> str:
    """Render a matched entry as a ``suggested_tool_sequence`` prompt block."""
    sequence = entry.reusable_pattern[len("pattern:") :].strip()
