```python
#!/usr/bin/env python3
"""
Automatic knowledge-base writer.

Runs at the end of every successful task, extracts a reusable record from the
task result, and upserts it into `knowledge/entries.jsonl`.

Recorded per observation
------------------------
    task_type               e.g. "refactor_module"
    input_signature_hash    sha256[:16] of the *normalized* task input
    steps                   tool/step sequence, in order
    latency_ms              last / mean / p50 / samples
    token_cost              last / total / mean
    output_shape            structural description of the final output
    confidence              increments on every repeat observation

Dedupe rules
------------
    * composite key  = task_type + "::" + input_signature_hash
    * a repeat observation with the same signature hash updates the existing
      entry (confidence += 1) instead of appending a new line
    * the same hash seen under a *different* task_type is folded into the
      existing entry and recorded under `alias_task_types`

Usage
-----
    # end-of-task hook (also importable: from kb_writer import record_task)
    kb_writer record --task task_result.json
    cat task_result.json | kb_writer record -

    # seed the base from the last 30 days of task logs (240 entries today)
    kb_writer --backfill
    kb_writer --backfill --days 30 --target 240 --log-dir logs --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

KNOWLEDGE_DIR = Path(os.environ.get("KB_DIR", "knowledge"))
ENTRIES_PATH = KNOWLEDGE_DIR / "entries.jsonl"
LOG_DIR = Path(os.environ.get("KB_LOG_DIR", "logs"))

BACKFILL_DAYS = int(os.environ.get("KB_BACKFILL_DAYS", "30"))
BACKFILL_TARGET = int(os.environ.get("KB_BACKFILL_TARGET