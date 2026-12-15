```python
"""Retrieval-augmented planning.

`ContextInjector` sits in front of the planner. Before a task is planned it:

1. derives a ``trigger_signature`` from the task type + normalized input,
2. queries the knowledge base for the top-k (default 3) prior-success entries
   (exact signature match first, then embedding similarity >= 0.80),
3. prepends them to the planner prompt inside a ``<prior_success_patterns>`` block,
4. records per-task telemetry and emits daily ``kb_hit_rate`` / ``kb_delta_ms``
   aggregates (duration with injection minus a 7-day non-injection baseline).
"""

from __future__ import annotations

import hashlib
import math
import re
import statistics
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import (
    Callable,
    Deque,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

__all__ = [
    "TOP_K",
    "SIMILARITY_THRESHOLD",
    "BASELINE_WINDOW_DAYS",
    "PriorEntry",
    "InjectionResult",
    "TaskTelemetry",
    "DailyAggregate",
    "KnowledgeBase",
    "InMemoryKnowledgeBase",
    "Planner",
    "ContextInjector",
    "normalize_input",
    "trigger_signature",
    "cosine_similarity",
]

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #

TOP_K = 3
SIMILARITY_THRESHOLD = 0.80
BASELINE_WINDOW_DAYS = 7
MAX_INJECTED_TOKENS = 512
SIGNATURE_PREFIX_LEN = 16
EMBEDDING_DIM = 512
PROMPT_BLOCK_TAG = "prior_success_patterns"

# --------------------------------------------------------------------------- #
# Input normalization / signatures
# --------------------------------------------------------------------------- #

_RE_WHITESPACE = re.compile(r"\s+")
_RE_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_RE_UUID = re.compile(
    r"\b[0-9a-f]{8