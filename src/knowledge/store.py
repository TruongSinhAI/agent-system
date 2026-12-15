"""Automatic knowledge-capture pipeline.

This module implements a self-updating knowledge base that learns from every
completed task.  It is intentionally dependency-free (stdlib only): embeddings
fall back to a hashed bag-of-words vector when no external embedder is supplied,
and SQLite's bundled FTS5 module provides full-text search.

Components
----------
``KnowledgeStore``
    SQLite + FTS5 backed store with the schema
    ``(id, kind, key, value, tags, source_task_id, score, created_at,
    last_used_at, use_count)``.

``capture()``
    Hook invoked at task completion.  Extracts candidate entries of kind
    ``pattern`` (recurring prompt -> output shape), ``term`` (domain
    vocabulary), ``tool_recipe`` (successful tool-call sequences) and
    ``gotcha`` (recovered errors).

``dedup``
    Near-duplicates are detected by cosine similarity over embeddings with a
    0.92 threshold; a near-duplicate increments ``use_count`` instead of
    inserting a new row.

``retrieve()``
    Retrieval used for prompt injection, ranked by
    ``score * recency_decay * log(1 + use_count)``.

Example
-------
    store = KnowledgeStore("memory/kb.sqlite3")
    runner.on_complete(store.capture)              # hook
    prompt = store.inject_into_prompt(prompt)      # retrieval injection
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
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
    "KnowledgeStore",
    "KnowledgeEntry",
    "Kind",
    "CAPTURE_THRESHOLD",
    "SIM_THRESHOLD",
]


# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

#: Kinds of knowledge that can be captured.
Kind = str
KIND_PATTERN = "pattern"
KIND_TERM = "term"
KIND_TOOL_RECIPE = "tool_recipe"
KIND_GOTCHA = "got