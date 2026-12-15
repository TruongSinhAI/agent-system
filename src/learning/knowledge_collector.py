"""
post_task_distillation.py

Automatic post-task knowledge distillation hook.

After every *successful* task completion, this hook folds the run into a compact,
deduplicated knowledge base keyed by a normalized **task signature**
(intent + toolchain + parameters).

What gets distilled per task
----------------------------
(a) normalized task signature  -> intent + toolchain + normalized parameters
(b) winning execution plan     -> ordered plan steps that actually succeeded
(c) final artifact / answer    -> artifact pointer + digest + short preview
(d) compact "how this was solved" summary

Stored record (upserted, keyed by `signature_hash`)
---------------------------------------------------
    signature_hash      str   stable dedupe key
    plan_steps[]        list  winning plan, one entry per step
    tools_used[]        list  canonical toolchain
    duration_ms         int   rolling-average wall clock
    token_cost          int   rolling-average token spend
    verification_score  float rolling-best verification score (0..1)
    hit_count           int   how many tasks collapsed into this row
    last_seen           float epoch seconds of most recent occurrence

Debounce
--------
All writes are keyed by `signature_hash`, so 501 near-identical tasks in a day
produce **one** row with `hit_count == 501`, not 501 rows. A short coalescing
window additionally merges bursts of the same signature into a single store
flush.

Wiring
------
`attach_to_task_completion_handler()` wraps an existing completion handler so
the distillation runs as a *non-blocking* async step bounded by a 200 ms
timeout. It never blocks, never raises into the task path, and is a no-op for
failed/cancelled tasks.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

log = logging.getLogger("knowledge.distillation")

__all__ = [
    "KnowledgeEntry",
    "TaskSignature",
    "normalize_signature",
    "distill_task",
    "KnowledgeBase",
    "InMemoryKnowledgeStore",
    "PostTaskDist