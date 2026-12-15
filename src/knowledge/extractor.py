"""Post-task learning pipeline.

After every task completes, an extractor turns the task record into a
structured `KnowledgeEntry` which is:

  1. appended to ``data/knowledge_base/entries.jsonl`` (JSONL, one entry/line),
  2. indexed into a SQLite FTS5 table at ``data/knowledge_base/index.db`` for
     keyword + tag retrieval,
  3. kept bounded by an LRU-by-recency eviction policy (max 5000 entries) so the
     knowledge base compounds without unbounded growth.

On top of that, an auto-extraction pass runs after *every* completed task (not
only failures): ``KnowledgeExtractor.extract(task_record)`` parses the task's
prompt, plan, tool calls and final output and emits typed ``CandidateEntry``
objects carrying ``{category, trigger_pattern, procedure, confidence,
source_task_id}``.  Candidates scoring >= 0.7 are auto-committed to
``kb/entries/`` as JSON; those scoring 0.4-0.7 are parked in ``kb/pending/``
for human review.  Wire the pass into the task lifecycle with
``wire_into_scheduler(scheduler)`` (or ``scheduler.add_post_completion_hook(
PostCompletionHook().run)``) from ``src/core/scheduler.py`` so it fires for all
318 daily tasks.

Typical use::

    from learning.pipeline import LearningPipeline, PostCompletionHook

    pipeline = LearningPipeline()
    hook = PostCompletionHook(pipeline=pipeline)

    def on_task_done(task):
        pipeline.learn(task)          # extract -> persist -> index -> evict

    pipeline.recall("refactor sql migrations", tags=["sql"], limit=5)

    # src/core/scheduler.py
    wire_into_scheduler(scheduler)    # post-completion callback, every task
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_KB_DIR = Path(os.environ.get("KB_DIR",