```python
"""Automatic knowledge capture for completed tasks.

Every task run is handed to :meth:`KnowledgeBase.capture` from the task
runner's ``finally`` block.  ``capture`` is cheap and side-effect free unless
the entry passes the capture gate:

    verification_result == "verified_success"  AND
    task_type has been executed >= MIN_EXECUTIONS (default 3)

Qualifying runs are appended as a single JSONL record to
``data/kb/entries.jsonl``.  Every run (pass or fail) is also appended to an
attempts ledger (``data/kb/attempts.jsonl``) so that ``query`` can compute a
real success_rate per approach instead of assuming every recorded approach
worked.

Public surface
-------------
    kb.capture(task_record)          -> Optional[dict]   # runner finally block
    kb.query(task_type, top_k=3)     -> List[dict]       # ranked prior approaches
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

VERIFIED_SUCCESS = "verified_success"
MIN_EXECUTIONS = 3
DEFAULT_ENTRIES_PATH = Path("data/kb/entries.jsonl")
DEFAULT_ATTEMPTS_PATH = Path("data/kb/attempts.jsonl")
EMBEDDING_DIM = 256
SIGNATURE_LEN = 16

#: keys that never contribute to an input_signature (they make runs unique but
#: are not part of the *shape* of the problem).
VOLATILE_INPUT_KEYS = frozenset(
    {
        "timestamp",
        "ts",
        "created_at",
        "updated_at",
        "request_id",
        "requestid",
        "trace_id",
        "traceid",
        "run_id",
        "runid",
        "session_id",
        "sessionid",
        "correlation_id",
        "nonce",
        "uuid",
        "id",
    }
)

#: fallback taxonomy; replaced by