```python
"""Success-trace knowledge store.

Records a JSONL trace every time a task completes successfully (not only when
it fails), so that frequently reused *winning* tool sequences can be mined and
replayed as a prior for future planning.

Storage layout
--------------
    data/knowledge/success_traces.jsonl

Each line is a self-contained JSON object:

    {
      "schema_version": 1,
      "trace_id": "...",
      "task_type": "...",
      "signature": {"task_type": "...", "slots": ["...", "..."]},
      "tool_sequence": ["tool_a", "tool_b"],
      "sequence_key": "tool_a->tool_b",
      "prompt_excerpt": "...",
      "duration_ms": 1234,
      "token_cost": 567,
      "recorded_at": "2024-01-01T00:00:00+00:00",
      "expires_at": "2024-01-31T00:00:00+00:00"
    }

The file is kept on a 30-day rolling window: every write prunes records whose
`expires_at` has passed, so the store never grows without bound.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = 1

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "data/knowledge"))
SUCCESS_TRACES_PATH = KNOWLEDGE_DIR / "success_traces.jsonl"

#: Rolling retention window. Records older than this are pruned on every write.
RETENTION_DAYS = 30

#: How much of the prompt to keep alongside the trace (for debugging only).
PROMPT_EXCERPT_CHARS = 280

#: Upper bound on how many entity slots we keep per signature.
MAX_SLOTS = 12

_LOCK = threading.RLock()

# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

_SEQ_SPLIT_RE = re.compile(r"\s*(?:->|=>|>>|,|\|)\s*")
_TOOL_NAME_RE = re.compile(r"[^a-z0-9_.\-:/]+")

#: Filler verbs that are stripped from tool names when normalizing.
_TOOL_NOISE_TOKENS = {"the", "a", "an", "tool", "call", "function", "step"}

_QUOTED_RE = re.compile(r"[\"'“‘]([^\"'”’]{2,80})[\"'”’]")
_URL_RE = re.compile(r"\b(?:https?://|file://)\S+")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]{2,}\b")
_PATH_RE = re.compile(r"(?<![\w])[/~][\w./-]{2,}")
_ID_RE = re.compile(r"\b(?=[A-Za-z0-9_-]*\d)[A-Za-z][A-Za-z0-9_-]{3,}\b")
_ISO_DATE_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
)
_VERSION_RE = re.compile(r"\bv?\d+(?:\.\d+)+\b")
_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?%?(?![\w.])")
_CAPITALIZED_RE = re.compile(
    r"\b(?:[A-Z][a-z0-9]+)(?:\s+(?:of|the|for|and|de|von)?\s+[A-Z][a-z0-9]+){0,3}\b"
)

#: Stopwords that never count as an entity slot.
_SLOT_STOPWORDS = {
    "please", "could", "would", "should", "can", "will", "the", "this", "that",
    "these", "those", "here", "there", "then", "when", "where", "which", "what",
    "how", "why", "and", "but", "for", "from", "with", "about", "into", "onto",
    "task", "file", "code", "test", "run", "use", "using", "make", "need",
    "want", "like", "just", "also", "some", "any", "all", "one", "two", "three",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def normalize_tool_name(name: Any) -> str:
    """Lowercase, trim and canonicalize a single tool/call name."""
    if name is None:
        return ""
    if not isinstance(name, str):
        # Tolerate mapping-style call records, e.g. {"tool": "read_file"}.
        if isinstance(name, Mapping):
            for key in ("tool", "name", "function", "tool_name", "id"):
                if isinstance(name.get(key), str):
                    return normalize_tool_name(name[key])
            name = " ".join(str(v) for v in name.values())
        else:
            name = str(name)

    slug = _TOOL_NAME_RE.sub("_", name.strip().lower()).strip("_")
    slug = re.sub(r"_{2,}", "_", slug)

    parts = [p for p in slug.split("_") if p and p not in _TOOL_NOISE_TOKENS]
    if parts:
        slug = "_".join(parts)
    return slug


def normalize_tool_sequence(tool_sequence: Any) -> List[str]:
    """Extract the normalized tool-call sequence from a variety of inputs.

    Accepts:
      * ``["read_file", "edit_file"]``
      * ``[{"tool": "read_file"}, {"name": "edit_file"}]``
      * ``"read_file -> edit_file -> run_tests"``
      * ``[{"role": "assistant", "tool_calls": [{"function": {"name": ...}}]}]``
    """
    if tool_sequence is None:
        return