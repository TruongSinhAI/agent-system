"""Automatic knowledge-capture pipeline.

This module implements a self-updating knowledge base that learns from every
completed task.  It is intentionally dependency-free (stdlib only): embeddings
fall back to a hashed bag-of-words vector when no external embedder is supplied,
and the journal is a plain append-only JSONL file.

Components
----------
``KnowledgeStore``
    JSONL-backed store rooted at ``knowledge/entries.jsonl``.  One JSON object
    per line: ``{id, ts, task_type, input_signature, action_taken, outcome,
    verifier_score, tags, embedding_id, seen_count}``.

    * ``add(entry)``      -- append one entry (write side).
    * ``query(text, k=5)`` -- nearest-neighbour lookup by cosine similarity.
    * ``dedupe()``        -- collapse near-duplicates (cosine > 0.94) so repeated
      identical tasks live as a single entry with an incrementing ``seen_count``.

``AutoIngest``
    Hook intended for the task runner's ``finally`` block.  It writes exactly one
    entry per task containing the task type, the normalized input signature, the
    action sequence taken, and the final outcome.

``dedup``
    Near-duplicates are detected by cosine similarity over hashed bag-of-words
    embeddings with a 0.94 threshold; a near-duplicate increments ``seen_count``
    instead of inserting a new row.

Example
-------
    store = KnowledgeStore("knowledge/entries.jsonl")
    runner.on_complete(AutoIngest(store))         # finally-block hook
    hits = store.query("rewrite failing parser tests", k=5)
    report = store.dedupe()
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field, asdict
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
    "AutoIngest",
    "QueryHit",
    "D