```python
#!/usr/bin/env python3
"""
kb-seed: one-time bootstrap of an empty knowledge base from existing artifacts.

Instead of waiting for retrieval failures to teach the knowledge base anything,
this script proactively seeds it from three sources:

  (a) The task log -- extracts the top-20 highest-frequency task signatures and
      writes one entry per signature, annotated with the most common successful
      execution profile observed for that signature.

  (b) Existing runbooks, docs, and READMEs in the repo -- chunked into
      retrievable entries, each carrying a source citation.

  (c) Operator corrections and manual overrides recorded in the last 30 days.

Every seeded entry is tagged:
    provenance:    bootstrap
    confidence:    low
    expires_after: 30d

A companion audit command (`kb audit --stale`) prunes or promotes entries based
on how often retrieval actually changed an outcome, so low-confidence seeds
either earn their keep or expire quietly.

Usage:
    python kb-seed.py [--top-n 20] [--dry-run] [--verbose]

Exit codes:
    0  success
    1  fatal error (missing task log, write failure, etc.)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import textwrap
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_TOP_N = 20
BOOTSTRAP_TAG = "bootstrap"
DEFAULT_CONFIDENCE = "low"
DEFAULT_EXPIRY_DAYS = 30
CORRECTION_WINDOW_DAYS = 30

SEED_OUTPUT_PATH = Path("kb_seeded_entries.jsonl")
DOC_EXTENSIONS = {".md", ".rst", ".txt", ".adoc"}
DOC_DIR_NAMES = {"docs", "doc", "runbooks", "runbook", "guides", "wiki"}
SKIP_DIR_NAMES = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__",
    ".venv", "venv", "env", ".tox", "dist", "build", ".mypy_cache",
}

