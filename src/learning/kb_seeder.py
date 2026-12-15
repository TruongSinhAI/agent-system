#!/usr/bin/env python3
"""Nightly knowledge-base seeder.

Mines ``logs/tasks.jsonl`` for the highest-scoring tasks per task type and
distils them into retrievable pattern entries under ``knowledge/entries/``.

Cron (nightly, 02:15 server time, after the daily log rotation)::

    15 2 * * * cd /srv/agent && /usr/bin/python3 scripts/seed_knowledge_base.py --log /var/log/kb-seeder.log 2>&1

One-off bootstrap of the currently-empty knowledge base from the last 7 days
of the 735 recorded tasks (produces 20-50 entries)::

    python3 scripts/seed_knowledge_base.py --seed

Entry schema (one JSON object per file, ``knowledge/entries/<id>.json``)::

    {
      "id":                 "kb-1f3c9a2b4d6e",
      "task_type":          "refactor",
      "signature_embedding": [0.0312, -0.1180, ...],   # L2-normalised, dim 256
      "pattern":            "winning prompt/plan text",
      "provenance_task_id": "task-0417",
      "score":              0.94,
      "times_retrieved":    0,
      "times_applied":      0,
      "created_at":         "2024-06-01T02:15:07+00:00"
    }

Deduplication is by cosine similarity > 0.92 on ``signature_embedding``; a
near-duplicate is merged into the existing entry (``times_applied`` is
incremented, score/pattern kept at the strongest observed value) instead of
writing a new file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPO_ROOT =