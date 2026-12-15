"""src/core/distiller.py — automatic post-task episodic distillation.

After every successful task the executor hands the finished task + trace to
``TaskDistiller.ingest()``.  The distiller extracts an *intent signature*, the
*tool-call sequence*, the *parameters that worked*, the *retries that were
avoided*, and the *wall-clock / token cost*, then upserts a compact episodic
entry into the knowledge base keyed by an embedding of the intent signature
plus a normalized task-type tag.

Guarantees
----------
* every entry is capped at ``MAX_ENTRY_TOKENS`` (300) tokens;
* near-duplicates (cosine similarity > ``DUPLICATE_COSINE_THRESHOLD`` = 0.92)
  are collapsed into the existing entry instead of creating a new one;
* a match bumps ``reuse_count`` / ``last_reused_at`` so the KB
  self-prioritizes proven episodes;
* ``ingest()`` is best-effort and never raises — and the executor still calls
  it inside a non-blocking ``try/except`` so a distillation failure can never
  fail a task.

Executor wiring (src/core/executor.py, task completion hook)::

    from src.core.distiller import get_distiller

    distiller = get_distiller()
    ...
    # after a task succeeds
    try:
        await distiller.ingest(task, trace)
    except Exception:                                  # pragma: no cover
        logger.debug("episodic distillation skipped", exc_info=True)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_ENTRY_TOKENS",
    "DUPLICATE_COSINE_THRESHOLD",
    "EpisodicEntry",
    "TaskDistiller",
    "get_distiller",
]

MAX_ENTRY_TOKENS = 300
DUPLICATE_COSINE_THRESHOLD = 0.92
DEFAULT_EMBEDDING_DIM