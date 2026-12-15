"""Automatic post-task knowledge extraction pipeline.

After every completed task the pipeline:

1. Serialises the task record -- ``{task_prompt, tool_call_sequence,
   resolved_arguments, final_output, duration, token_cost}`` -- and hands it
   to :mod:`core.learning.kb_extractor`.
2. Runs a single cheap-LLM pass constrained by a fixed output schema::

       {
         "key":                str,
         "value":              str,
         "trigger_conditions": [str, ...],
         "confidence":         float,   # 0.0 - 1.0
         "source_task_id":     str
       }

3. Upserts every candidate fact into the knowledge base store, deduplicating
   by *normalised* ``trigger_conditions``: when the cosine similarity between
   the new trigger embedding and an existing entry is ``>= 0.92`` the fact is
   merged into the existing entry and its ``hit_count`` is incremented instead
   of creating a duplicate.

Entries are persisted append-only in ``kb/entries.jsonl`` and kept searchable
through a rolling FAISS index in ``kb/index.faiss`` (with numpy / pure-python
fallbacks so the module never hard-fails on a missing optional dependency).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "TaskRecord",
    "KnowledgeEntry",
    "KnowledgeExtractor",
    "extract_after_task",
    "get_extractor",
    "EXTRACTION_SCHEMA",
    "SIMILARITY_THRESHOLD",
]

# --------------------------------------------------------------------------- #
# Optional dependencies (the module degrades gracefully without them).        #
# --------------------------------------------------------------------------- #

try:  # pragma: no cover - optional
    import numpy as _np
except Exception:  # pragma: no cover
    _np = None

try:  # pragma: no cover - optional
    import faiss as _faiss
except Exception:  # pragma: no cover
    _faiss = None


# --------------------------------------------------------------------------- #
# Configuration                                                               #
# --------------------------------------------------------------------------- #

KB_DIR = Path(os.environ.get("KB_DIR", "kb"))
ENTRIES_PATH = KB_DIR / "entries.jsonl"
INDEX_PATH = KB_DIR / "index.faiss"

#: Cosine similarity at/above which two trigger_conditions are considered the
#: same trigger and therefore merged (hit_count++) instead of duplicated.
SIMILARITY_THRESHOLD = float(os.environ.get("KB_SIM_THRESHOLD", "0.92"))

#: Facts below this confidence are discarded before they can pollute the store.
MIN_CONFIDENCE = float(os.environ.get("KB_MIN_CONFIDENCE", "0.35"))

#: Cheap model used for the extraction pass (override with KB_CHEAP_MODEL).
CHEAP_MODEL = os.environ.get("KB_CHEAP_MODEL", "gpt-4o-mini")

#: Embedding dimensionality for the rolling index.
EMBEDDING_DIM = int(os.environ.get("KB_EMBEDDING_DIM", "384"))

#: Rebuild the rolling index after this many upserts.
INDEX_REBUILD_EVERY = int(os.environ.get("KB_INDEX_REBUILD_EVERY", "32"))

#: Compact ``entries.jsonl`` once this many tombstoned (merged) records exist.
COMPACTION_TOMBSTONE_LIMIT = int(os.environ.get("KB_COMPACTION_LIMIT", "64"))

EXTRACTION_SCHEMA: Dict[str, Any] = {
    "name": "kb_extraction",
    "strict": True,
    "schema": {
