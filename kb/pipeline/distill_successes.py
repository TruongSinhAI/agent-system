#!/usr/bin/env python3
"""Nightly KB distillation: turn raw successful task traces into proven patterns.

Reads the last 24h of *successful* task traces, clusters them by task_signature
(normalized intent + hash of the tool sequence), and emits one structured entry
per signature into ``kb/entries/*.json`` -- but only when that signature has been
observed at least ``--min-occurrences`` (default 3) times in the window, so the
knowledge base fills with proven patterns instead of noise.

Expected volume is ~512 traces/night; the job is idempotent and safe to re-run
(overlapping windows are de-duplicated via ``kb/.state.json``).

Trace record (JSON, one per line, under ``traces/``)::

    {"id": "...", "ts": "2024-05-01T22:13:04Z", "ok": true,
     "intent": "Rotate the TLS cert for api.acme.io",
     "tools": [{"tool": "http.get", "params": {...}}, ...],
     "duration_ms": 41233, "token_cost": 8120}

Entry schema written to ``kb/entries/<task_signature>.json``::

    {id, task_signature, intent, tool_sequence, params_that_worked,
     duration_ms, token_cost, first_seen, last_seen, reuse_count, confidence}

A retrieval index is kept at ``kb/index.sqlite`` (FTS5).

Usage::

    python kb/distill.py                 # nightly run
    python kb/distill.py --dry-run       # report, write nothing
    python kb/distill.py search "rotate tls cert"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Iterable, Iterator

ROOT = Path(__file__).resolve().parent.parent
TRACES_DIR = Path(os.environ.get("KB_TRACES_DIR", ROOT / "traces"))
KB_DIR = Path(os.environ.get("KB_DIR", ROOT / "kb"))
ENTRIES_DIR = KB_DIR / "entries"
INDEX