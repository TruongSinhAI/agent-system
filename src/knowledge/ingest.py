```python
#!/usr/bin/env python3
"""One-time backfill for the agent knowledge base.

Walks the most recent task traces, clusters them by ``task_class``, and
synthesizes ~10-20 canonical playbook entries that are written into the
agent knowledge store at ``.agent/knowledge.db``.

The clustering + synthesis logic in this module is the same logic the
runtime capture hook uses when a task completes; this script simply runs
it over historical traces so the store is never cold-started from zero.

Usage::

    python scripts/backfill_knowledge.py \
        --traces-dir .agent/traces \
        --limit 288 \
        --dry-run

    python scripts/backfill_knowledge.py --commit
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_DB_PATH = Path(".agent/knowledge.db")
DEFAULT_TRACES_DIR = Path(".agent/traces")
DEFAULT_LIMIT = 288
MIN_ENTRIES = 10
MAX_ENTRIES = 20
MIN_CLUSTER_SIZE = 3
EMBEDDING_DIM = 384

# ---------------------------------------------------------------------------
# Text normalization
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9_]+")

_STOPWORDS = frozenset(
    """
    a an the and or but if then else when while for to of in on at by with
    without from into about over under is are was were be been being do does
    did doing have has had having i me my we our you your it its this that
    these those as so than can could should would will shall may might must
    please help make use using used
    """.split()
)

# Patterns that vary per-task and must be generalized into placeholders so
# that traces of "the same kind of task" collapse onto one trigger pattern.
_VOLATILE_PATTERNS: List[Tuple[re.Pattern, str]] = [
   