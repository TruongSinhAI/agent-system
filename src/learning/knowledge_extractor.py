"""
kb.extraction
=============

Automatic knowledge-extraction pipeline.

Runs after every completed task (and nightly via cron) and turns finished
task runs into durable, retrievable knowledge entries.

Pipeline stages
---------------
1. CAPTURE   - task input, plan, tool calls, final output, duration.
2. CLASSIFY  - one cheap-LLM pass decides whether the run produced a reusable
               pattern (novel API usage, working prompt template,
               recovered-from-error recipe, or domain fact).
3. EMBED     - the trigger_signature is embedded with a sentence-transformer.
4. DEDUPE    - cosine similarity > 0.92 against existing entries merges into
               the existing record (hits / avg_success_delta) instead of
               inserting a duplicate.
5. PERSIST   - qualifying entries are written to the knowledge base store as
               JSON records:

               {id, kind, trigger_signature, content, source_task_id,
                embedding, hits, avg_success_delta, created_at, last_used_at,
                decay_score}

CLI
---
    kb extract --task <id>          # extract from one completed task
    kb extract --since 24h          # extract from every task in a window

Cron
----
    kb install-cron                 # writes the nightly job:
                                    #   0 3 * * *  kb extract --since 24h
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger("kb.extraction")

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KB_HOME = Path(os.environ.get("KB_HOME", Path.home() / ".kb"))
KB_STORE_PATH = KB_HOME / "knowledge_base.json"
KB_TASKS_PATH = KB_HOME / "tasks.json"
KB_EXTRACT_LOG_PATH = KB_HOME / "extraction.log"

DEFAULT_EMBED_MODEL = os.environ.get("KB_EMBED_MODEL", "all-MiniLM-L6-v2")
DEFAULT_CLASSIFIER_MODEL = os.environ.get("KB_CLASSIFIER_MODEL", "gpt-4o-mini")

EMBEDDING_DIM = int(os.environ.get("KB_EMBEDDING_DIM", "384"))

# Cosine similarity above which two trigger signatures are considered the same
# piece of knowledge.  Matches merge instead of duplicating.
DEDUP_THRESHOLD = float(os.environ.get("KB_DEDUP_THRESHOLD", "0.92"))

# Classifier must be at least this confident for an entry to be written.
MIN_CLASSIFIER_CONFIDENCE = float(os.environ.get("KB_MIN_CONFIDENCE", "0.60"))

# Exponential decay half-life, in days, for `decay_score`.
DECAY_HALF_LIFE_DAYS = float(os.environ.get("KB_DECAY_HALF_LIFE_DAYS", "30.0"))

# Nightly cron schedule for `kb extract --since 24h`.
CRON_SCHEDULE = os.environ.get("KB_CRON_SCHEDULE", "0 3 * * *")

# Kinds of reusable pattern the classifier may emit.
KIND_NOVEL_API = "novel_api_usage"
KIND_PROMPT_TEMPLATE = "prompt_template"
KIND_ERROR_RECOVERY = "error_recovery_recipe"
KIND_DOMAIN_FACT = "domain_fact"
KIND_NONE = "none"

VALID_KINDS = (KIND_NOVEL_API, KIND_PROMPT_TEMPLATE, KIND_ERROR_RECOVERY, KIND_DOMAIN_FACT)


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def new_id() -> str:
    return "kb_" + uuid.uuid4().hex[:16]


_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([smhdw])", re.IGNORECASE)
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def parse_window(spec: str) -> timedelta:
    """Parse a human window spec: '24h', '90m', '7d', '30s', '2w'."""
    spec = (spec or "").strip().lower()
    if re.fullmatch(r"\d+", spec):          # bare number == hours
        spec += "h"
    total = timedelta(0)
    found = False
    for amount, unit in _DURATION_RE