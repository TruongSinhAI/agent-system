"""
knowledge/kb.py — Auto-ingestion of completed task trajectories into the knowledge base.

Design goals
------------
1. Every task that reaches a terminal state (success / failure / cancelled / timeout)
   is serialized into a compact, queryable record and ingested automatically.
2. Records are stored in SQLite (`knowledge/kb.sqlite`) with an embedding column so the
   knowledge base is both relational and vector-searchable.
3. Deduplication: incoming trajectories are compared against existing records by
   cosine similarity of the normalized intent embedding. If similarity > 0.92 the
   existing record is *reinforced* (seen_count / success_count / stats rolled up)
   instead of appended. The KB therefore converges on proven patterns rather than
   accumulating raw logs.
4. A seed routine ingests the full corpus of today's completed tasks (309) as the
   initial corpus.
5. An auto-capture pipeline runs at the end of every task: it extracts
   (task_type, inputs_hash, action_sequence, tools_used, duration_ms, outcome),
   derives a deterministic signature, and upserts the row into `kb_entries` under a
   composite key of task_type+signature. A `kb_fts` FTS5 index over the payload text
   keeps the store full-text searchable. `record(task)` / `retrieve(signature, k=3)`
   let the store grow from 0 to N entries with no manual curation.

Usage
-----
    from knowledge.kb import KnowledgeBase

    kb = KnowledgeBase()                      # creates knowledge/kb.sqlite on first use
    kb.ingest(task_result)                    # called automatically on terminal state
    hits = kb.recall("move the invoice to /archive", k=5)

    kb.record(task)                           # auto-capture at end of every task
    kb.retrieve(signature, k=3)               # replay the captured pattern

CLI:
    python -m knowledge.kb ingest-today --limit 309
    python -m knowledge.kb recall "send the weekly report"
    python -m knowledge.kb stats
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field,