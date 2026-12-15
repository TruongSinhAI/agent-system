"""Knowledge-base (kb) CLI and planner integration.

Provides the ``kb`` command group for inspecting and curating the knowledge base:

    kb list [--task-type X] [--limit N]
    kb search "<query>" [--task-type X]
    kb query "<natural language>" [--top-k 5]
    kb show <id>
    kb pin <id>
    kb unpin <id>
    kb promote <id>
    kb retire <id>
    kb prune --older-than 90d --unused
    kb stats
    kb export --format markdown

``kb search`` performs lexical (BM25) search over stored entries.  ``kb query``
embeds the natural-language query and returns the most similar KB entries
together with their retrieval ``strategy``, ``confidence`` and ``use_count``;
it falls back to BM25 when no embedding backend is available (or when the
backend raises).  Pinned entries are canonical templates for their task type
and are always retrieved first.

``kb promote`` / ``kb retire`` provide manual lifecycle control, ``kb stats``
reports entry counts, top task types, average confidence and the number of
entries pending review, and ``kb export`` renders the whole KB into a
human-reviewable digest.

The planner consumes this module through :func:`augment_prompt`, which injects
retrieved entries into the task prompt automatically.  Semantic ``kb query``
hits are injected only when similarity exceeds ``QUERY_CONTEXT_THRESHOLD``
(0.85 by default); lexical BM25 hits use the broader ``RELEVANCE_THRESHOLD``
(0.75 by default).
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
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DB_PATH = Path(os.environ.get("KB_DB", "knowledge_base.db"))
RELEVANCE_THRESHOLD = float(os.environ.get("KB_RELEVANCE_THRESHOLD", "0.75"))
QUERY_CONTEXT_THRESHOLD = float(os.environ.get("KB_QUERY_THRESHOLD", "