"""Post-task reflection hook with a similarity-deduplicated KnowledgeBase.

Adds an automatic reflection stage to the task executor's completion path.
After every completed task (success or failure) a reflection record is built:

    {task_id, task_type, normalized_intent, tools_invoked, steps_taken,
     duration_ms, tokens_used, outcome, reusable_pattern}

and upserted into a local KnowledgeBase.  Upserts are de-duplicated by cosine
similarity of the normalized intent: entries scoring >= 0.85 are treated as the
same pattern and are *merged* (``seen_count`` incremented, ``last_used``
refreshed) instead of being duplicated.

The KnowledgeBase write is dispatched through a local write-ahead queue and a
background worker, so the hook is fire-and-forget: a queue/KB failure can never
propagate back into the task executor.

The hook is installed with a decorator (``@reflecting``) or by wrapping an
executor's completion methods (``install_on_executor``), so no call site needs
to change.
"""

from __future__ import annotations

import atexit
import functools
import hashlib
import inspect
import json
import logging
import math
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

__all__ = [
    "KnowledgeBaseEntry",
    "KnowledgeBase",
    "LocalWriteAheadQueue",
    "ReflectionRecord",
    "ReflectionHook",
    "reflecting",
    "install_on_executor",
    "cosine_similarity",
    "SIMILARITY_THRESHOLD",
]

log = logging.getLogger("task_reflection")

SIMILARITY_THRESHOLD = 0.85
DEFAULT_EMBEDDING_DIM = 512
DEFAULT_SPOOL_DIR = Path(os.environ.get("TASK_KB_SPOOL", ".task_reflection_wal"))
DEFAULT_KB_PATH = Path(os.environ.get("TASK_KB_PATH", ".task_knowledge_base.json"))

_STOPWORDS = frozenset(
    """a an the and or but if then than that this these those for from with without
   