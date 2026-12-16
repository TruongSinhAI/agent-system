"""PrefetchAgent — runs before task execution and injects prior successful runs.

On each incoming task the agent:

1. Queries ``knowledge/base.jsonl`` for entries whose ``task_type`` matches the
   incoming task, falling back to hybrid similarity (cosine over embeddings
   combined with a Jaccard index over the recorded ``tool_sequence``) when no
   exact task-type match exists.
2. Ranks candidates by ``(task_type match, hit_count desc)`` and keeps the
   top-3.
3. Renders them into a compact "prior successful runs" block.
4. Injects that block into the planner's system prompt under a hard 400-token
   budget (tiktoken, with a character-based fallback when tiktoken is
   unavailable). Entries that do not fit are dropped from the tail.
5. Is gated by the ``prefetch.enabled`` feature flag.
6. Logs a ``prefetch_delta`` field — latency and token cost of the prefetching
   run versus the equivalent non-prefetching run — so the value of prefetching
   is measurable.

In addition, :class:`PrecedentAgent` is a lightweight prefetch/resolution pass
that runs *before* task execution. It looks the task's input signature up in
``knowledge/base.jsonl``; when a record is found with ``seen_count >= 3`` the
stored ``winning_approach`` is injected into the prompt as a precedent block
and exploratory steps are skipped. A ``precedent_hit`` flag is logged on every
task so the hit rate can be measured.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

logger = logging.getLogger("prefetch_agent")

MAX_INJECTED_TOKENS = 400
TOP_K = 3
EMBEDDING_WEIGHT = 0.6
JACCARD_WEIGHT = 0.4

DEFAULT_KB_PATH = os.path.join("knowledge", "base.jsonl")
PRECEDENT_MIN_SEEN = 3
MAX_PRECEDENT_TOKENS = 400

FEATURE_FLAG = "prefetch.enabled"
FEATURE_FLAG_ENV = "PREFETCH_ENABLED"
DEFAULT_ENABLED = True

BLOCK_HEADER =