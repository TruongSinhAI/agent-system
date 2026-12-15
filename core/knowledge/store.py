Auto-capture pipeline for the agent knowledge base.

Every completed task is written back into a local SQLite store (``knowledge.db``)
so that recurring task types improve instead of being rediscovered.

Capture record (per completed task)::

    {
        "task_signature": {"intent": <normalized intent>, "tool_calls": [...]},
        "approach_steps": [<step>, ...],
        "params": {...},
        "duration_ms": float,
        "outcome": "success" | "failure",
        "verification_evidence": <text or structured evidence>,
    }

The primary key is ``signature_hash`` = SHA-256 of the canonical JSON
representation of the normalized task signature (normalized intent + tool calls).
Because that hash is UNIQUE, repeated task types UPDATE the existing row
(``hit_count`` incremented, last ``N`` successful traces retained) instead of
inserting a duplicate.

Main table columns: id, signature_hash, intent_text, steps_json, hit_count,
success_count, fail_count, last_used_at, avg_duration_ms, quality_score.

Successful traces (steps + params + evidence + duration) are kept in the
auxiliary ``task_traces`` table, trimmed to the most recent ``max_traces``
successful entries per signature.

Write-through capture path
--------------------------

On top of the signature-keyed table above, every completed task is appended
unconditionally to the ``ingest_traces`` table as a structured record::

    {
        "task_id": str,
        "intent": str,
        "tool_sequence": [str, ...],
        "args_hash": str,
        "duration_ms": float,
        "token_cost": int,
        "verification_result": "success" | "failure" | "unverified",
        "timestamp": <ISO-8601 UTC>,
    }

``KnowledgeStore.ingest(trace)`` deduplicates on ``args_hash``: the row is
keyed by that hash and the highest-scoring variant survives (score blends
verification outcome, token efficiency and latency), while losing variants only
bump ``hit_count``/``variant_count``.

``KnowledgeStore.compact()`` is the nightly job: it clusters near-duplicate
``args_hash`` values (Jaccard similarity over normalized intent tokens plus tool
sequence) and folds each cluster into a single generalized ``playbook`` entry,
retaining the best-scoring member's payload and the summed hit counts.
``maybe_compact()`` runs it at most once per ``NIGHTLY_INTERVAL_SECONDS``.

Previously the store sat at 0 entries while 1212 tasks ran; the write-through
path plus ``install_write_through`` removes that 100% learning-signal loss.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from