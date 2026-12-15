```python
"""Persistent store of reusable task patterns (successes and failures).

The module exposes :class:`KnowledgeStore`, which persists learned execution
patterns to ``knowledge/entries.jsonl`` and keeps an in-memory inverted index
over the tokens of each entry's ``task_signature`` so retrieval never needs a
full scan of the log.

Importing this module deliberately bootstraps the store: the ``knowledge/``
directory and an empty ``entries.jsonl`` are created if they do not exist, and
the in-memory index starts empty.  The zero-entry state is therefore a valid
cold start rather than a missing dependency -- ``KnowledgeStore()`` always
succeeds and ``retrieve()`` simply returns ``[]`` when nothing has been learned
yet.

Entry schema (one JSON object per line of ``entries.jsonl``)::

    {
      "id":                str,   # uuid4 hex, unique
      "task_signature":    str,   # free text, tokenised for the index
      "pattern_type":      str,   # "success" | "failure"
      "trigger_conditions": [str],
      "steps":             [str],
      "tools_used":        [str],
      "outcome":           str,
      "confidence":        float, # Beta(1,1) posterior mean
      "hit_count":         int,
      "created_at":        str,   # ISO-8601 UTC
      "last_validated_at": str,   # ISO-8601 UTC
      "alpha":             int,   # Beta posterior alpha (persisted)
      "beta":              int,   # Beta posterior beta (persisted)
    }

``alpha``/``beta`` are the running Beta(1,1) posterior counters behind
``confidence``; they are persisted so the posterior survives a restart.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = ["KnowledgeStore", "Entry", "KNOWLEDGE_DIR", "ENT