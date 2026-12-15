```python
"""Persistent, self-improving knowledge base for TaskRunner.

This module provides three cooperating pieces:

1. ``KnowledgeBase`` -- an intentionally small ("empty-but-wired") store backed by
   SQLite at ``data/kb.sqlite``.  It exposes ``add``, ``query``, ``record_hit``
   and ``prune`` and nothing else, so it can be dropped into any runner.

2. ``KnowledgeCaptureHook`` -- a hook object that is invoked from
   ``TaskRunner.post_run()``.  For every task whose ``verification_score`` is at
   or above ``CAPTURE_THRESHOLD`` (0.85) it extracts a reusable pattern
   (``task_type``, ``input signature``, ``winning approach``) and upserts it into
   the knowledge base with a ``confidence`` weighted by the verification score.

3. ``TaskRunner`` -- the thin runner that wires the hook in: ``pre_run`` queries
   the knowledge base and prepends the top-k entries to the prompt under a
   ``## Relevant prior patterns`` heading; ``post_run`` delegates to the capture
   hook.

Embeddings are produced by an optional sentence-transformer model when one is
installed, otherwise by a dependency-free hashing (feature-hashing / trigram)
embedder so the module always works out of the box.  Both produce L2-normalised
dense vectors, so cosine similarity is a plain dot product.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "KnowledgeBase",
    "KnowledgeEntry",
    "KnowledgeHit",
    "KnowledgeCaptureHook",
    "TaskRunner",
    "DEFAULT_DB_PATH",
    "CAPTURE_THRESHOLD",
    "PRIOR_PATTERNS_HEADING",
]

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "kb.sqlite"

CAPTURE_THRESHOLD = 0.85
DEFAULT_TOP_K = 5
DEFAULT_MIN_SCORE = 0.75
DEFAULT_STALE_DAYS = 9