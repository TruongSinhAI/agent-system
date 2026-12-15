```python
#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) maintenance for the task agent.

Subcommands
-----------
kb seed      Bulk-mine historical task logs into KB entries.
kb health    Report entry count, average confidence, staleness, duplicate rate
             and coverage by task type.  Exits non-zero when the coverage of
             any high-volume task type falls below the configured floor
             (default 50 %).
kb promote   Manually raise the trust level (confidence) of one entry.
kb prune     Archive low-value entries (stale and/or weakly supported).

Exit codes
----------
0  success
1  usage / runtime error (missing entry, unreadable logs, bad confidence, ...)
2  `kb health` coverage floor violated
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = Path(os.environ.get("KB_DB", ".agent/kb.json"))
DEFAULT_LOGS_DIR = Path(os.environ.get("KB_LOGS_DIR", ".agent/logs"))
DEFAULT_ARCHIVE_PATH = Path(os.environ.get("KB_ARCHIVE", ".agent/kb.archive.jsonl"))

SEED_WINDOW_DAYS = 30          # `kb seed --days`
STALE_DAYS = 30                # `kb health` staleness horizon
PRUNE_STALE_DAYS = 90          # `kb prune --stale-days`
COVERAGE_FLOOR = 50.0          # % below which `kb health` fails
HIGH_VOLUME_MIN_TASKS = 20     # a task type is "high-volume" at/above this count
MIN_CONFIDENCE = 0.10
MAX_CONFIDENCE = 1.0
PRUNE_CONFIDENCE_CEILING = 0.50  # entries above this are never pruned as "weak"
PRUNE_MIN_HITS = 3               # entries with more hits than this are protected

EXIT_OK = 0
EXIT_ERROR = 