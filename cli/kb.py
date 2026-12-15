kb.py — Knowledge Base CLI and Task Planner Integration

Provides a `kb` command group for managing a local knowledge base with hybrid
BM25 + embedding retrieval, plus wiring into the task planner.

CLI surface:

    kb search <query> [--k N]        ranked precedents with scores + hit counts
    kb stats                         counts, top-hit signatures, cache hit rate,
                                     average plan-replay savings (ms / tokens)
    kb prune --stale-days 30         archive never-hit entries older than N days
    kb export --format jsonl         stream the store as JSON Lines
    kb import <file>                 merge a JSONL/JSON export back in

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints).
"""

import argparse
import json
import math
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")

STOPWORDS = frozenset(
    """a an and are as at be but by for from had has have how i if in into is it
    its of on or so that the their then there these they this to was we what when
    where which who will with you your""".split()
)


def tokenize(text: str) -> List[str]:
    """Lowercase alphanumeric tokenization with stopword removal."""
    if not text:
        return []
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in STOPWORDS]


def signature(text: str, max_tokens: int = 12) -> str:
    """Canonical signature used for hit aggregation."""
    return " ".join(tokenize(text)[:max_tokens])


def _now() -> datetime:
    return datetime.now()


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return