Post-task reflection hook with a similarity-deduplicated KnowledgeBase.

Adds an automatic reflection stage to the task executor's completion path.
After every completed task (success or failure) a reflection record is built:

    {task_id, task_type, normalized_intent, tools_invoked, steps_taken,
     duration_ms, tokens_used, outcome, reusable_pattern}

and upserted into a local KnowledgeBase.  Upserts are de-duplicated by cosine
similarity of the normalized intent: entries scoring >= 0.85 are treated as the
same pattern and are *merged* (``seen_count`` incremented, ``last_used``
refreshed) instead of being duplicated.

On top of that, a post-task knowledge extraction hook runs after every
*successful* task completion.  It serializes

    {task_type, inputs_hash, tool_chain_used, duration_ms, tokens_used,
     output_pattern}

into a knowledge base entry using the episode schema

    {id, kind: 'episode', task_type, tags[], tool_sequence[], duration_ms,
     created_at, embedding}

Episodes are de-duplicated by a hash of ``task_type`` + ``tool_sequence``: a
repeat of the same key increments the entry's ``seen_count`` (and refreshes
``last_seen``) instead of writing a duplicate row.  The hook is wired into the
task executor's ``on_success`` callback via ``install_on_success``, so the
currently-empty knowledge base (0 entries) starts accumulating from today's
599 tasks onward.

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
    "EPISODE_KIND",
    "EpisodeEntry",
    "EpisodeExtractor",
    "episode_key",
    "inputs_hash",
    "serialize_episode",
    "post_task_extraction",
    "install_on_success",
]

log = logging.getLogger("task_reflection")

SIMILARITY_THRESHOLD = 0.85
DEFAULT_EMBEDDING_DIM = 512
DEFAULT_SPOOL_DIR = Path(os.environ.get("TASK_KB_SPOOL", ".task_reflection_wal"))
DEFAULT_KB_PATH = Path(os.environ.get("TASK_KB_PATH", ".task_knowledge_base.json"))

EPISODE_KIND = "episode"

_STOPWORDS = frozenset(
    """a an the and or but if then than that this these those for from with without
    into over under at by of on in to is are was were be been being it its as not no
    nor so do does did having have has had he she they them their we you your i me my
    mine us our can will just should now also may might must shall would could very
    too only own same each few more most other some such all any both about against
    between during before after above below up down out off once here there when where
    while why how what which who whom versus via per using used use uses get got make
    made run ran set put call called load save write read parse emit return""".split()
)


def _stable_hash(*parts: Any) -> str:
    """Deterministic short hex digest over an arbitrary sequence of parts."""
    payload = "\x1f".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def normalize_intent(text: str) -> str:
    """Lowercase, strip punctuation and stopwords, collapse whitespace."""
