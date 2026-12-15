"""`kb distill` — mine recent task-execution traces into knowledge-base drafts.

`kb distill` scans the tail of the task-execution trace log (default: the last
7 days, which on the current corpus covers all 231 tasks), groups the traces by
a *task-type signature*, and emits candidate knowledge-base entries as JSON
drafts under ``knowledge_base/candidates/``.

Each candidate carries:

* the trigger signature (task type + normalised tool/parameter sequence),
* the parameter/tool sequence that actually succeeded,
* observed duration and retry statistics,
* a confidence score derived from how many times the pattern repeated.

``kb distill --apply`` promotes *reviewed* candidates into the live KB
(``knowledge_base/entries.json``, currently 0 entries).  ``kb distill --dry-run``
only previews what would be emitted.  A ``distilled_at`` watermark is persisted
after every mining run so subsequent runs only look at new traces.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

# --------------------------------------------------------------------------- #
# Layout / defaults
# --------------------------------------------------------------------------- #

KB_HOME = Path(os.environ.get("KB_HOME", Path.cwd())).resolve()

TRACE_LOG = KB_HOME / "kb" / "state" / "traces" / "traces.jsonl"
KB_DIR = KB_HOME / "knowledge_base"
CANDIDATE_DIR = KB_DIR / "candidates"
LIVE_KB_FILE = KB_DIR / "entries.json"
WATERMARK_FILE = KB_DIR / ".distill_watermark.json"

DEFAULT_WINDOW_DAYS = 7
DEFAULT_MIN_OCCURRENCES = 2
DEFAULT_MIN_CONFIDENCE = 0.35
CANDIDATE_VERSION = 1
KB_SCHEMA_VERSION = 1

#: Repetition that saturates the confidence contribution (10 repeats == 1.0).
_SATURATION_COUNT = 10.0
#: Occurrences per day that saturate the "density" contribution.
_SATURATION_DENSITY = 0.5

_TOOL_RE =