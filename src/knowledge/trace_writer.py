```python
"""
kb.py — automatic knowledge-base writer for agent task runs.

Behaviour
---------
* Runs at the *end of every task* (see :meth:`KnowledgeBase.finalize`, the
  :func:`track` decorator and the :class:`TaskSession` context manager).
* ``SUCCESS_DEGRADED`` / ``PARTIAL`` outcomes always emit a full **entry**::

      {
        "id":               str,
        "task_signature":   str,   # normalized task text + tool-sequence hash
        "outcome":          str,
        "degradation_reason": str | None,
        "winning_strategy": str,
        "failed_attempts":  [str, ...],
        "latency_ms":       int,
        "timestamp":        float,   # unix seconds
        "embedding":        [float, ...],
        ...
      }

* ``SUCCESS`` emits a lightweight **pattern** entry *only* when the same
  ``task_signature`` has been observed ``>= 3`` times; the pattern stores the
  fastest observed tool sequence as the canonical strategy.
* :meth:`KnowledgeBase.bootstrap_from_history` backfills the KB from existing
  run logs (default window: 30 days).
* :meth:`KnowledgeBase.query` returns the top-k entries by vector similarity
  with a recency tiebreak.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "Outcome",
    "KBEntry",
    "TaskResult",
    "HashingEmbedder",
    "KnowledgeBase",
    "TaskSession",
    "track",
]


# --------------------------------------------------------------------------- #
# Outcomes
# --------------------------------------------------------------------------- #
class Outcome:
    SUCCESS = "SUCCESS"
    SUCCESS_DEGRADED = "SUCCESS_DEGRADED"
    PARTIAL = "PARTIAL"
    FAILURE = "FAILURE"

    #: outcomes that always produce a full knowledge-base entry
    ENTRY_OUTCOMES = frozenset({SUCCESS