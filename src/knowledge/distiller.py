src/core/knowledge/distiller.py

Post-task knowledge distillation.

Runs after every *successful* task.  It extracts the reusable shape of the work
that was just performed and appends a structured record to the knowledge base:

    {
      "task_id":           str,
      "intent":            str,
      "tool_sequence":     [str, ...],
      "inputs_hash":       str,
      "duration_ms":       int,
      "tokens":            int,
      "resolution_notes":  str,
      "reusable_pattern":  str,
      "hit_count":         int,
      "created_at":        str,   # ISO-8601, UTC
      "last_used":         str    # ISO-8601, UTC
    }

Deduplication is semantic, not exact: a candidate is compared against every
stored record with a bag-of-words cosine similarity over
``intent + tool_sequence``.  Anything above :data:`SIMILARITY_THRESHOLD` (0.92)
is treated as the same pattern and *merged* into the existing entry -- its
``hit_count`` is incremented, ``last_used`` is stamped, and the timing/token
counters and tool chain are folded in.  Below the threshold the record is
appended as a brand new entry.

Public API::

    distiller = TaskDistiller("knowledge")
    kb_entry_id = distiller.ingest(task_result)   # -> str, the entry id

Nightly roll-up (cron + CLI)::

    kb distill --window 7d

clusters the recorded traces by ``task_type``, extracts the recurring shape of
each cluster (the most common tool-call sequence, the average latency and the
average token cost) and writes one human-readable markdown rule file per task
type to ``knowledge/rules/<task_type>.md``::

    For <task_type>: prefer <tool sequence>; typical cost <N> tokens / <T> ms;
    avoid <anti-pattern>.

Every generated rule carries a ``confidence`` field (occurrences of the winning
pattern divided by the total number of traces in the cluster) and a
``source_traces`` list of the task ids that contributed to it.

Lifecycle wiring (src/core/runner.py)::

    from src.core.knowledge.distiller import on_task_complete

    class Runner:
        ...
        def _on_task_complete(self, task, result):
            if not result.success:
                return                      # only successful tasks are distilled
            on_task_complete(task_result=result, store=self.knowledge_base,
                             distiller=self.distiller)

Distillation is best-effort: any internal failure is logged and swallowed so it
can never break the task pipeline.

"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import shlex
import subprocess
import sys
import threading
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "KnowledgeEntry",
    "TaskDistiller",
    "TraceRecord",
    "Rule",
    "cosine_similarity",
    "on_task_complete",
    "nightly_distill",
    "install_cron",
    "cron_line",
    "main",
]

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #

SIMILARITY_THRESHOLD = 0.92
MAX_ENTRIES = 10_000
FLUSH_EVERY = 25
ENTRIES_DIRNAME = "entries"
NOTES_LIMIT = 8

# Nightly roll-up tunables.
NIGHTLY_CRON = "17 3 * * *"          # 03:17 UTC every night
DEFAULT_WINDOW = "7d"
RULES_DIRNAME = "rules"
TRACES_DIRNAME = "traces"
MIN_CLUSTER_TRACES = 2               # below this a task_type is not distilled
MIN_OCCURRENCES = 2                  # a pattern must recur to become a rule
MAX_RULES_PER_TYPE = 12
MAX_SOURCE_TRACES = 24
_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([dwm])\s*$", re.IGNORECASE)
_WINDOW_UNITS = {"d": 1, "w": 7, "m": 