"""Automated knowledge-capture pipeline.

This module implements the *self-improvement* half of the agent stack:

1. **Capture** -- every successful task emits a structured :class:`LessonRecord`
   that is appended, append-only, to ``data/knowledge/lessons.jsonl``.
   Capture is designed to be wired up as a *post-task hook*::

       # src/hooks/post_task.py
       from src.knowledge.compactor import capture_from_hook
       capture_from_hook(hook_payload)

2. **Compact** -- a nightly job (:func:`compact`) clusters lessons by embedding
   cosine similarity (``> 0.85`` by default) and promotes any cluster that has
   ``>= 3`` occurrences into a curated knowledge-base entry carrying a canonical
   ``when_to_apply`` trigger string.

3. **CLI** -- exposed through the ``kb`` command group::

       kb capture --since 24h
       kb compact --min-occurrences 3
       kb nightly            # alias used by cron / scheduler

Only the standard library is required.  A pluggable embedder hook is provided so
a real embedding model can be dropped in without touching the pipeline::

    KB_EMBEDDER=my.module.my_embed_fn   # fn(text: str) -> Sequence[float]
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import importlib
import json
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

__all__ = [
    "LessonRecord",
    "CuratedEntry",
    "capture",
    "capture_from_hook",
    "compact",
    "nightly_compaction",
    "load_lessons",
    "main",
    "build_parser",
]

log = logging.getLogger("kb.compactor")

# --------------------------------------------------------------------------- #
# Paths / tunables
# --------------------------------------------------------------------------- #

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KB_DIR = Path(os.environ.get("KB_DIR", _REPO_ROOT / "data" / "knowledge"))

LESSONS_PATH = Path(os.environ.get("KB_LESSONS_PATH", _KB_DIR / "lessons.jsonl"))
CURATED_PATH = Path(os.environ.get("KB_CURATED_PATH", _KB_DIR / "curated.jsonl"))
TASK_RUNS_PATH = Path(os.environ.get("KB_TASK_RUNS_PATH", _KB_DIR / "task_runs.jsonl"))

SCHEMA_VERSION = 1
EMBEDDING_DIM =