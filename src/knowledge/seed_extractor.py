```python
#!/usr/bin/env python3
"""
knowledge_seed.py -- Automatic knowledge-base (KB) seeding pipeline.

Runs at the end of every task batch. For each completed task it extracts:

  1. task signature  -- normalized template with variable slots masked
  2. winning prompt / tool plan
  3. token count
  4. wall-clock duration
  5. retry / correction steps

and persists one JSON entry per signature at:

    knowledge/entries/{signature_hash}.json

Entry schema (exactly):

    {
      "signature":       str,
      "template_id":     str,
      "best_plan":       list[str],
      "avg_tokens":      float,
      "avg_latency_ms":  float,
      "success_count":   int,
      "last_used":       str,   # ISO-8601 UTC
      "quality_score":   float
    }

The pipeline can also *backfill* from an existing run log so that the KB
starts non-empty instead of at zero entries.

Success Distillation
--------------------
A nightly pass over completed task traces. For every trace it extracts:

    (task_signature, tool_sequence, args_hash, latency, token_cost, outcome)

Recurring patterns are promoted into KB entries with the distillation schema:

    {
      "id":                str,
      "pattern_signature": str,
      "winning_strategy":  list[str],
      "avg_latency_ms":    float,
      "avg_tokens":        float,
      "sample_task_ids":   list[str],
      "confidence":        float,
      "created_from":      str
    }

The knowledge base currently starts empty, so it is seeded by backfilling the
last 7 days of the 657 successful tasks. Traces are clustered by normalized
task signature (lowercased, digits and UUIDs stripped) and an entry is emitted
for every signature seen at least MIN_CLUSTER_SIZE (3) times.

Usage
-----
    # normal end-of-batch hook (reads the batch file produced by the runner)
    python knowledge_seed.py record --batch runs/batch_0042.json

    # backfill from today's 468-task run log
    python knowledge_seed.py backfill --log runs/2025-06-11.jsonl

    # backfill + report
    python knowledge_seed.py backfill --log runs/2025-06-11.jsonl --report

    # nightly Success Distillation over the last 7 days of traces
    python knowledge_seed.py distill --log runs/traces.jsonl --days 7

    # distill + report
    python knowledge_seed.py distill --log runs/traces.jsonl --days 7 --report

Exit codes: 0 on success, 1 on fatal error, 2 on partial failure (some tasks
skipped). Partial failures never abort the batch hook.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_ROOT = Path(os.environ.get("KB_ROOT", "knowledge"))
ENTRIES_DIR = KB_ROOT / "entries"
INDEX_PATH = KB_ROOT / "index.json"
SCHEMA_VERSION = 1

# A plan step is only kept as "winning" if the task itself succeeded.
SUCCESS_STATUSES = {"success", "succeeded", "ok", "completed", "done"}
FAILURE_STATUSES = {"failure", "failed", "error", "timeout", "cancelled"}

# Quality score weights. They are normalised so the score lands in [0, 1].
Q_W_SUCCESS = 0.45
Q_W_TOKENS = 0.20
Q_W_LATENCY = 0.20
Q_W_RETRY = 0.15

# Reference points used to turn raw tokens/latency into a 0..1 efficiency.
TOKEN_BUDGET = 40_000      # >= this many tokens scores 0 efficiency
LATENCY_BUDGET_MS = 600_000  # >= this many ms scores 0 efficiency

RETRY_PENALTY_PER_STEP = 0.15
RETRY_PENALTY_CAP = 0.75

# --- Success Distillation tuning knobs ------------------------------------- #

#: A signature must be seen at least this many times to be promoted.
MIN_CLUSTER_SIZE = 3

#: Nightly backfill window for the initial seed of the empty KB.
DISTILL_WINDOW_DAYS = 7

#: Expected number of successful tasks in that window (sanity check only).
DISTILL_EXPECTED_TASKS = 657

#: Upper bound on task ids retained per promoted pattern.
MAX_SAMPLE_TASK_IDS = 25

#: Confidence floor: a pattern must succeed at least this often to be kept.
MIN_CONFIDENCE = 0.60


# --------------------------------------------------------------------------- #
# Signature normalisation
# --------------------------------------------------------------------------- #

#: Ordered list of (compiled regex, replacement) rules used to mask variable
#: slots. Order matters: structural patterns first, then free text.
_MASK_RULES: List[Tuple[re.Pattern, str]] = [
    # ISO-8601 timestamps / dates
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"), "<TIME>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "<DATE>"),
    # UUIDs
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<UUID>"),
    # long hex digests (git shas, md5, sha1 ...)
    (re.compile(r"\b(?:[0-9a-fA-F]{2}){8,}\b"), "<HEX>"),
    (re.compile(r"\b[0-9a-fA-F]{7,40}\b"), "<HEX>"),
    # URLs
    (re.compile(r"\b(?:https?|ftps?|ws|wss)://\S+", re.IGNORECASE), "<URL>"),
    # email
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+"), "<EMAIL>"),
    # IPv4
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<IP>"),
    # filesystem paths (absolute or ~/ relative)
    (re.compile(r"(?:~|/)[\w./\-]+"), "<PATH>"),
    # quoted strings
    (re.compile(r'"(?:[^"\\]|\\.)*"'), "<STR>"),
    (re.compile(r"'(?:[^'\\]|\\.)*'"), "<STR>"),
    # backticked code spans
    (re.compile(r"`[^`]*`"), "<CODE>"),
    # key=value pairs
    (re.compile(r"\b\w+=[^\s,;]+"), "<KV>"),
    # standalone numbers (ints / floats), longest first so 1.2.3 -> <NUM>.<NUM>.<NUM>
    (re.compile(r"\b\d+\.\d+\b"), "<NUM>"),
    (re.compile(r"\b\d+\b"), "<NUM>"),