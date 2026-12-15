#!/usr/bin/env python3
"""kb - knowledge base CLI.

`kb ingest` seeds the (initially empty) knowledge base from execution traces.

It scans the last N task traces for repeated patterns (same tool sequence,
same arguments, same entity names), emits candidate entries as JSON records
``{key, value, source_task_id, confidence, hit_count, created_at}`` into
``knowledge/base.json``, dedupes by normalized key, and prints a table of the
top-20 candidates with confidence scores.

Flags:
  --min-occurrences N   ignore patterns seen fewer than N times (default 3)
  --dry-run             compute + print, do not write knowledge/base.json
  --auto-accept 0.8     accept candidates with confidence >= threshold

Nightly cron (installed with --install-cron, no manual curation required):
  17 3 * * * cd <repo> && python3 kb.py ingest --min-occurrences 3 --auto-accept 0.8 \
      >> logs/kb-ingest.log 2>&1   # kb-ingest-nightly
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
TRACES_DIR = ROOT / "traces"
KB_PATH = ROOT / "knowledge" / "base.json"
LOG_DIR = ROOT / "logs"

TOP_N = 20
DEFAULT_MIN_OCCURRENCES = 3
DEFAULT_AUTO_ACCEPT = 0.8
DEFAULT_LAST_N = 50
CRON_TAG = "# kb-ingest-nightly"
CRON_SCHEDULE = "17 3 * * *"

_KEY_SEP = re.compile(r"[^a-z0-9]+")
_ENTITY_RE = re.compile(r"\b([A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,})*)\b")
_ID_RE = re.compile(r"\b([a-z]{2,10}[-_][0-9a-z]{4,})\b", re.I)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def