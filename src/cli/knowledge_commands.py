```python
#!/usr/bin/env python3
"""kb — knowledge-base CLI.

Subcommands
-----------
kb stats                 entry count, growth/day, type distribution,
                         top-N most retrieved, stalest entries
kb distill --window 7d   cluster similar entries, merge duplicates and
                         promote clusters hit >3x into knowledge/playbook.md
kb prune --confidence .5 --age 30d
                         demote or archive low-value entries

All subcommands are registered on the main argparse entrypoint (``main``),
which is also exposed as the ``kb`` console script.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

__version__ = "0.3.0"

KB_DIR_NAME = "knowledge"
META_DIR_NAME = ".kb"
RETRIEVAL_LOG = "retrievals.jsonl"
INDEX_CACHE = "index.json"
HISTORY_LOG = "history.json"
PLAYBOOK_NAME = "playbook.md"
ARCHIVE_DIR = "archive"
DEMOTED_DIR = "demoted"

DEFAULT_WINDOW = timedelta(days=7)
DEFAULT_CONFIDENCE = 0.5
DEFAULT_AGE = timedelta(days=30)
DEFAULT_SIMILARITY = 0.75
PROMOTION_HITS = 3
TOP_RETRIEVED = 10


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (tolerant of missing tz / trailing Z)."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
   