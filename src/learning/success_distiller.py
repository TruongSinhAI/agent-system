from __future__ import annotations

"""
success_distiller.py

Post-task 'Success Distiller' hook.

Runs after every task classified as SUCCESSFUL. Harvests the execution trace,
embeds the task signature, and either:

  * inserts a new candidate entry into knowledge_base/entries.jsonl, or
  * deduplicates against an existing entry (cosine similarity > 0.92) and
    increments that entry's `use_count` and `confidence` instead.

Entry schema:
    {
      "id":                  str,
      "task_type":           str,
      "signature_embedding": list[float],
      "strategy":            str,
      "tool_sequence":       list[str],
      "preconditions":       dict,
      "observed_metrics":    dict,
      "confidence":          float,
      "created_at":          str (ISO-8601 UTC),
      "source_task_id":      str
    }

(+ bookkeeping fields: `signature`, `use_count`, `last_seen_at`, `schema_version`)

Wired into the task lifecycle as:

    on_task_complete(task, result)

It is NON-BLOCKING: the call returns immediately after enqueuing the harvest
job on a single background worker. Any failure inside harvesting is logged and
swallowed — harvesting can never fail the task that produced it.
"""

import atexit
import hashlib
import json
import logging
import math
import os
import queue
import re
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger("success_distiller")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_PATH = Path(os.environ.get("SUCCESS_DISTILLER_KB_PATH", "knowledge_base/entries.jsonl"))
EMBEDDING_DIM = int(os.environ.get("SUCCESS_DISTILLER_EMBED_DIM", "256"))
SIMILARITY_THRESHOLD = float(os.environ.get("SUCCESS_DISTILLER_SIM_THRESHOLD", "0.92"))
BASE_CONFIDENCE = float(os.environ.get("SUCCESS_DISTILLER_BASE_CONFIDENCE", "