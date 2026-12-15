```python
"""Automatic knowledge seeding from the task execution log.

This module turns the raw task execution log into durable, reusable knowledge.

Pipeline
--------
1. Scan the task execution log (JSONL or JSON array) record by record.
2. Extract ``(task_signature, approach, outcome, duration, tool_calls)`` tuples.
3. Cluster the tuples by task type.
4. Rank the successful patterns by frequency and confidence.
5. Write the top-N highest-frequency successful patterns into
   ``knowledge/patterns/*.md`` with YAML frontmatter::

       ---
       source: 'auto-seeded'
       task_type: <type>
       occurrences: <int>
       success_rate: <float>
       last_updated: <ISO-8601 timestamp>
       ---

Wiring
------
* Post-batch hook: :func:`run_post_batch_hook` (registered via
  :func:`register_post_batch_hooks`) fires automatically after every
  ``SEED_BATCH_SIZE`` (50) completed tasks.
* CLI: ``system kb seed --dry-run`` is served by :func:`build_parser` /
  :func:`seed_command`, which the ``system`` entrypoint mounts under the
  ``kb`` subcommand group.

Only entries previously written by this seeder (``source: 'auto-seeded'``) are
overwritten; hand-authored pattern files are never touched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_LOG_PATH = Path("logs") / "tasks.jsonl"
KNOWLEDGE_DIR = Path("knowledge") / "patterns"
FRONTMATTER_SOURCE = "auto-seeded"

#: A seeding pass runs automatically after every N completed tasks.
SEED_BATCH_SIZE = 50
DEFAULT_MIN_CONFIDENCE = 0.7
DEFAULT_TOP_N = 25
MIN_OCCURRENCES = 3

SUCCESS_OUTCOMES = {"success", "succeeded", "completed", "ok", "pass", "passed", "resolved"}
FAILURE_OUTCOMES = {"failure", "failed", "error", "timeout", "cancelled", "canceled", "aborted"}
COMPLETED_OUTCOMES = SUCCESS_OUTCOMES | {"done", "finished", "closed"}

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_WS_RE = re.compile(r"\s+")


def _utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaskRecord:
    """A single ``(task_signature, approach, outcome, duration, tool_calls)`` tuple."""

    task_signature: str
    approach: str
    outcome: str
    duration: float | None
    tool_calls: Tuple[str, ...]
    task_type: str
    confidence: float
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @property
    def succeeded(self) -> bool:
        return self.outcome.strip().lower() in SUCCESS_OUTCOMES

    @property
    def failed(self) -> bool:
        return self.outcome.strip().lower() in FAILURE_OUTCOMES


@dataclass
class PatternCandidate:
    """A clustered, ranked candidate knowledge entry."""

    task_type: str
    task_signature: str
    occurrences: int
    success_rate: float
    approaches: Counter
    tools: Counter
    mean_duration: float | None
    mean_confidence: float
    examples: List[TaskRecord] = field(default_factory=list)

    @property
    def slug(self) -> str:
        return slugify(self.task_signature)

    @property
    def filename(self) -> str:
        digest = hashlib.sha1(self.task_signature.encode("utf-8")).hexdigest()[:8]
        return f"{slugify(self.task_type, max_len=48)}--{digest}.md"

    def render(self, *, source: str = FRONTMATTER_SOURCE, timestamp: str | None = None) -> str:
        stamp = timestamp or _utcnow()
        lines: List[str] = ["---"]
        lines.append(f"source: '{source}'")
        lines.append(f"task_type: {yaml_scalar(self.task_type)}")
        lines.append(f"occurrences: {self.occurrences}")
        lines.append(f"success_rate: {self.success_rate:.3f}")
        lines.append(f"last_updated: {stamp}")
        lines.append("---")
        lines.append("")
       