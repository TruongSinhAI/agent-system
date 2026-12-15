```python
"""`learn` CLI -- mine the knowledge base for recurring playbooks and report health.

Commands
--------
learn mine  [--since 7d] [--min-count 3] [--top 20] [--inject]
    Clusters knowledge entries by ``task_type`` and then by prompt-embedding
    similarity, and emits ranked "playbooks": recurring task signatures that
    carry their most frequent winning plan/tool sequence, median duration and
    success count.  Markdown is written to ``reports/playbooks/<date>.md`` (plus
    a JSON sidecar index used by the retriever).  With ``--inject`` (or at task
    start via :func:`prepare_task`) the top 5 matching playbooks are injected
    into the system prompt through a retriever call.

learn stats [--min-entries 3]
    Prints entry count, coverage (% of task_types with >= N entries) and the
    retrieval hit-rate observed by the retriever.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_SINCE = "7d"
DEFAULT_MIN_COUNT = 3
DEFAULT_TOP = 20
INJECT_TOP = 5
KB_PATH = Path(".learn/knowledge.jsonl")
EVENTS_PATH = Path(".learn/retrieval_events.jsonl")
REPORT_DIR = Path("reports/playbooks")
DEFAULT_SIMILARITY = 0.72
EMBED_DIM = 256

INJECTION_HEADER = "## Learned playbooks (auto-injected)"

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_TOKEN_RE = re.compile(r"[a-z0-9]+")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def parse_since(value: str