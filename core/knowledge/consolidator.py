```python
"""Nightly knowledge-base consolidation job.

Run it from the repository root with::

    python -m core.knowledge.consolidator --run

The job performs five things, in this order:

1. **Score** every entry as ``use_count * recency_weight``, where
   ``recency_weight`` is an exponential decay with a 30-day half-life.
2. **Archive** entries whose score falls below the decay threshold into cold
   storage.  Nothing is ever deleted: archived entries keep their full payload
   and can be restored.
3. **Cluster** the surviving high-use entries and ask the LLM to synthesise
   each cluster into a single generalised rule.  The source entries are marked
   ``superseded`` (never deleted) and point at the synthesised rule.
4. **Detect contradictions** between entries that talk about the same thing
   but disagree, and emit a ``conflict_report`` for human review.  The job
   never auto-resolves a conflict.
5. **Snapshot** the resulting knowledge-base health into ``kb_health.json``,
   which the dashboard reads.

The module is deliberately dependency-free and safe to run in CI: every
external touch point (storage, embeddings, LLM) is behind a small protocol
with a deterministic in-repo fallback.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

__all__ = [
    "ConsolidationConfig",
    "Consolidator",
    "Entry",
    "JsonFileStore",
    "HealthSnapshot",
    "main",
]

LOG = logging.getLogger("core.knowledge.consolidator")

KB_SCHEMA_VERSION = 1
KB_HEALTH_SCHEMA_VERSION = 1
CONFLICT_REPORT_SCHEMA_VERSION = 1


# --------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_timestamp(value: Any) -> Optional[datetime