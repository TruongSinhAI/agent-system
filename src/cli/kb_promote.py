"""`agent kb` — knowledge-base curation commands.

Adds the `kb` command group to the agent CLI:

    agent kb list [--type procedure|fact|constraint] [--sort hit_count]
    agent kb search "query" [--top-k 5]
    agent kb promote <task_id>
    agent kb retire <entry_id> --reason <text>
    agent kb stats

`list` enumerates knowledge entries with optional type filtering and
sorting.  `search` performs embedding-based retrieval and prints matching
entry ids with their confidence scores.  `promote` manually distils a single
successful trace into a procedure entry, prompting for a parameterized
template and a short rule statement.  `retire` soft-deletes an entry while
preserving audit history.  `stats` reports entry count, coverage (percent of
today's task classes with a matching entry), and stale entries (>30 days
unhit).

`kb search` is also wired into the agent's task-start hook: the top-3
matching procedures are injected into the system prompt as 'prior art' and
their hit_count is incremented on use.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

DATA_ROOT = Path("data")
KB_DIR = DATA_ROOT / "knowledge"
TRACES_PATH = KB_DIR / "success_traces.jsonl"
ENTRIES_DIR = KB_DIR / "entries"
ARCHIVE_DIR = KB_DIR / "archive"
PROMOTE_INDEX = KB_DIR / "promotions.jsonl"
AUDIT_LOG = KB_DIR / "audit_log.jsonl"

DEFAULT_MIN_COUNT = 5
DEFAULT_MIN_SUCCESS = 0.95
AUDIT_STALE_DAYS = 30
PRUNE_STALE_DAYS = 60
STALE_UNHIT_DAYS = 30
PRIOR_ART_TOP_K = 3

FRONTMATTER_DELIM = "---"

ENTRY_TYPES = ("procedure", "fact", "