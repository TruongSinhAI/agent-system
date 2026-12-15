"""Automatic knowledge distillation for the agent execution loop.

Problem
-------
The knowledge base (KB) shipped with 0 entries even though the system runs
~363 tasks/day: completed tasks and the knowledge they produced were
discarded, so no learning loop existed.

This module adds a post-task hook, :class:`PostTaskDistiller`, invoked on task
completion, which distills three kinds of reusable knowledge:

1. ``procedure``          - the winning tool-call sequence
2. ``parameter_pattern``  - parameter patterns that resolved ambiguity
3. ``decision_rule``      - error-avoidance decisions

Each item is emitted as a KB entry::

    {
      "id":               "kb_<sha1>",
      "kind":             "procedure" | "parameter_pattern" | "decision_rule",
      "trigger_signature": "<sha256:task_type + normalized input>",
      "content":          {...},
      "source_task_id":   "task_...",
      "confidence":       0.0..1.0,
      "created_at":       "2024-01-01T00:00:00+00:00",
      "use_count":        0
    }

Entries are deduplicated by ``trigger_signature``; a candidate whose content
similarity to an existing entry with the same signature is >= 0.85 is treated
as a duplicate and only increments ``use_count`` instead of creating a new
entry.

CLI
---
    kb distill [--dry-run] [--tasks-file F] [--since ISO]
    kb prune --unused-days 30 [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_SCHEMA_VERSION = 1
KB_KINDS: Tuple[str, ...] = ("procedure", "parameter_pattern", "decision_rule")

#: Similarity threshold above which two