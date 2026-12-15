"""
One-time backfill job that seeds the (currently empty) knowledge base from
historical task executions.

What it does
------------
1. Mines every task record it can find:
     * the last ``--days`` days of task history (default 30), and
     * *all* retained logs under ``--logs-dir`` (rotation-safe, no cutoff).
2. Normalizes each record into a canonical ``signature`` so that runs of the
   same logical task collapse into one cluster (ids, numbers, paths, quoted
   literals, timestamps and hex blobs are masked out).
3. For every cluster with ``support >= --min-support`` (default 3) it emits a
   ``proven_playbook`` entry containing:
     * the most common (modal) step sequence,
     * median and p95 duration,
     * retry behaviour (share of runs that retried, mean/max attempts).
4. For every task type whose ``p95 > --anti-ratio * median`` (default 3x) it
   additionally emits an ``anti_playbook`` entry describing the hidden friction
   (tail latency, retry storms, dominant slow step).
5. Writes JSON Lines to ``data/kb/entries.jsonl``; every record carries
   ``confidence`` and ``support_count``.
6. Emits a human-readable seed report (default ``reports/kb_seed.md``).

Usage
-----
    python scripts/backfill_knowledge.py --days 30 --min-support 3 \
        --report reports/kb_seed.md

The job is idempotent: existing entries in the output file are preserved and
merged (backfilled entries are tagged ``"source": "backfill"``), so re-running
never duplicates knowledge.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

LOG = logging.getLogger("backfill_knowledge")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "data" / "kb" /