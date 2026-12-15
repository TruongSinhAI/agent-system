"""Retrieval-injection middleware and KB coverage reporting for agentctl.

Adds a pre-dispatch hook that looks up the knowledge base by ``task_signature``,
injects the top-3 matching entries into the planner context inside a
``<prior_execution>`` block, and records every decision to
``metrics/retrieval_events.jsonl`` as ``{task_id, kb_hits[], kb_miss, chosen_path}``.

Also provides the ``agentctl kb coverage --window 7d`` report: the fraction of
executed task signatures that had at least one KB hit, plus the top-N
uncovered high-frequency signatures.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "RetrievalInjectionMiddleware",
    "RetrievalEventLog",
    "JsonlKnowledgeBase",
    "KBHit",
    "normalize_signature",
    "kb_coverage",
    "cmd_kb_coverage",
    "register_kb_subcommands",
]

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

METRICS_DIR = Path(os.environ.get("AGENTCTL_METRICS_DIR", "metrics"))
RETRIEVAL_EVENTS_PATH = METRICS_DIR / "retrieval_events.jsonl"

DEFAULT_KB_PATH = Path(os.environ.get("AGENTCTL_KB_PATH", "kb/entries.jsonl"))

TOP_K = 3
PRIOR_EXECUTION_TAG = "prior_execution"

# Similarity bands -> planner path selection.
REPLAY_THRESHOLD = 0.82
ADAPT_THRESHOLD = 0.45

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


# --------------------------------------------------------------------------- #
# Task signature normalization
# --------------------------------------------------------------------------- #

_VOLATILE_PATTERNS: Sequence[tuple[re.Pattern[str], str]] = (
    (re.compile(r"\b[