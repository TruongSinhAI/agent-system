"""kb -- persistent, retrieval-augmented knowledge base for the agent runtime.

Subcommands
-----------
    kb search <query>        FTS5 lexical match blended with optional embedding
                             similarity; returns top-k entries together with the
                             task_signature each entry was distilled from.
    kb explain <entry_id>    Full entry, the source task trace it came from, and
                             every task it has been retrieved for since.
    kb stats                 Entries grouped by task_type, per-entry hit rate,
                             last-retrieved timestamp, and "dead" entries (never
                             retrieved within STALE_DAYS days).
    kb prune --dry-run       List entries falling below a usefulness threshold
                             derived from retrieval count vs. age.
    kb export --format jsonl Serialize the knowledge base (jsonl|json|csv).

Planner wiring
--------------
``KnowledgeBasePlanner`` performs a ``kb search`` automatically before dispatch
and records the winning ``entry_id`` back onto the entry (``record_win``) once
the dispatched task completes, so retrieval statistics stay accurate.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

__all__ = [
    "KnowledgeBase",
    "KBEntry",
    "RetrievalHit",
    "KnowledgeBasePlanner",
    "build_parser",
    "main",
]

DEFAULT_DB_PATH = os.environ.get(
    "KB_DB_PATH", os.path.expanduser("~/.local/share/agent-kb/kb.sqlite3")
)
EMBEDDING_DIM = int(os.environ.get("KB_EMBEDDING_DIM", "256"))
STALE_DAYS = float(os.environ.get("KB_STALE_DAYS", "30"))
DEFAULT_TOP_K = 5
DEFAULT_LEXICAL_WEIGHT = 0.65
PRUNE_THRESHOLD = float(os.environ.get("KB_PRUNE_THRESHOLD", "0.35"))
# A "healthy" entry is expected to be retrieved roughly this often.
EXPECTED_RETRIEVALS_PER_DAY = 0.20


# ---------------------------------------------------------------------------