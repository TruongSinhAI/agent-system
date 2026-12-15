kb.py — Knowledge Base CLI and Task Planner Integration

Provides a `kb` command group for managing a local knowledge base with hybrid
BM25 + embedding retrieval, plus wiring into the task planner.

CLI surface:

    kb distill --since 7d --min-confidence 0.7
                                 replays recent task traces, groups them by
                                 task_signature, and emits candidate entries
                                 from clusters that succeeded >=3 times with
                                 identical tool sequences; prints a diff-style
                                 preview before anything is written
    kb add --text "..." --tags a,b
                                 manual seeding of a single entry
    kb stats                     entry count, top 10 most-hit entries, entries
                                 never retrieved (dead weight), and entries
                                 stale beyond 30 days
    kb prune --confidence-below 0.4
                                 decays or removes entries whose last 10 uses
                                 failed

`kb distill` is also registered as the daily scheduled job so distillation
happens automatically without operator intervention.

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints).
"""

import argparse
import difflib
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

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
    """