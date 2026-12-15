```python
#!/usr/bin/env python3
"""
kb — auto-ingestion pipeline for the agent knowledge base.

The knowledge base starts empty. This module makes it fill itself:

  1. INGEST   after every successful task, extract
              (task_type, tool_sequence, params_that_worked, duration, retry_count)
              and upsert it into knowledge/entries/*.jsonl, deduped by a hash of
              (task_type + normalized_tool_sequence).

  2. COMPACT  a nightly job promotes every entry seen >= PROMOTE_THRESHOLD times
              into curated knowledge/curated/<category>.md with a confidence score.

  3. REPORT   `kb stats` prints entry count, growth rate and top-reused patterns.

Storage layout
--------------
  knowledge/
    entries/<hh>.jsonl     sharded append/upsert log, one JSON object per line,
                           sharded by the first two hex chars of the dedupe hash
    curated/<category>.md  regenerated nightly, human/agent readable
    .kb.lock               advisory lock for the compaction job

Stdlib only. Python 3.9+.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

KB_ROOT = Path(os.environ.get("KB_ROOT", "knowledge"))
ENTRIES_DIR = KB_ROOT / "entries"
CURATED_DIR = KB_ROOT / "curated"

PROMOTE_THRESHOLD = int(os.environ.get("KB_PROMOTE_THRESHOLD", "3"))
SHARD_COUNT = 256                      # 2 hex chars
MAX_PARAMS_KEYS = 24                   # cap params_that_worked per entry
DURATION_EWMA_ALPHA = 0.3              # exponential moving average for duration
NIGHTLY_CRON = "15 3 * * *"            # 03:15 every night

CATEGORY_MAP = {
    "build": "build",
    "test": "build",
    "lint": "build",
    "refactor": "code-editing",
    "edit": "code-editing",
    "search": "search",
    "grep": "search",
    "read": "search",
    "fetch": "network",
    "http": "network",
    "deploy": "ops",
    "migrate": "ops",
    "doc": "docs",
    "review": "review",
}