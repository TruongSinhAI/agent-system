"""Knowledge-base (kb) CLI and planner integration.

Provides the ``kb`` command group for inspecting and curating the knowledge base:

    kb list [--task-type X] [--limit N]
    kb search "<query>" [--task-type X]
    kb show <id>
    kb pin <id>
    kb unpin <id>
    kb prune --older-than 90d --unused
    kb stats

``kb search`` performs semantic search over stored embeddings with a BM25
fallback when no embedding backend is available (or when the backend raises).
Pinned entries are canonical templates for their task type and are always
retrieved first.

The planner consumes this module through :func:`augment_prompt`, which injects
retrieved entries into the task prompt automatically, but only when the top
retrieval relevance exceeds ``RELEVANCE_THRESHOLD`` (0.75 by default).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DB_PATH = Path(os.environ.get("KB_DB", "knowledge_base.db"))
RELEVANCE_THRESHOLD = float(os.environ.get("KB_RELEVANCE_THRESHOLD", "0.75"))
EMBEDDING_DIM = int(os.environ.get("KB_EMBEDDING_DIM", "384"))

# BM25 relevance is mapped onto [0, 1] so that it is comparable with cosine
# similarity for the planner's relevance gate.  A raw BM25 score of
# BM25_SATURATION maps to 0.75.
BM25_SATURATION = float(os.environ.get("KB_BM25_SATURATION", "12.0"))

# --------------------------------------------------------------------------- #
# Utilities
# --------------------------------------------------------------------------- #

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    """a an and are as at be but by for if in into is it no not of on or so the
    that the their then there these they this