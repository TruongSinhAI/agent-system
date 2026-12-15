```python
"""Nightly post-task knowledge distillation pipeline.

Entry point (cron):

    python -m src.knowledge.distill --since 24h

For every task completed since the cutoff, this module extracts a reusable
"distillate":

    1. a task signature      -- normalized intent + the tool calls that were used
    2. the winning plan      -- the execution plan that actually succeeded
    3. retries / self-corrections observed while producing that plan
    4. a one-line reusable heuristic

Distillates are deduplicated by cosine similarity (> 0.92 against existing
entries) and *merged* into the existing record rather than appended as a new
one.  The result is written as JSON Lines to ``data/knowledge/entries.jsonl``
with the schema::

    {id, signature, plan, heuristics, source_task_ids,
     use_count, created_at, last_used_at, confidence}

Flags:
    --dry-run             compute everything, report diffs, write nothing
    --min-confidence 0.6  drop merged entries whose confidence is below threshold
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = ["main", "Distiller", "KnowledgeEntry", "EntryStore", "parse_duration"]

LOG = logging.getLogger("knowledge.distill")

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_ENTRIES_PATH = Path("data/knowledge/entries.jsonl")
DEFAULT_TASKS_PATH = Path("data/tasks/tasks.jsonl")
DEFAULT_SINCE = "24h"
DEFAULT_MIN_CONFIDENCE = 0.6
DEFAULT_SIMILARITY_THRESHOLD = 0.92

EMBED_DIMS = 512

RECORD_FIELDS: Tuple[str, ...] = (
    "id",
    "signature",
    "plan",
    "heuristics",
    "source_task_ids",
    "use_count",
   