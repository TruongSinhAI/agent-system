`kb-stats` / `kb stats` and `kb export` CLI commands.

Prints knowledge-base health statistics:

* entry count by type (``failure``, ``success_pattern``, ``fact``)
* top 10 retrieved-entry hit counts
* retrieval precision proxy (share of retrieved entries cited in the final answer)
* stale entries (never retrieved in the last 30 days)
* duplicate / near-duplicate clusters

``kb stats`` additionally prints a table of entry count, the top 10 recurring
task types, average duration and average token cost per task type, plus a
``reuse candidates`` column listing task types seen at least 20 times that have
no cached template.

``kb export --format jsonl`` writes one normalised JSON object per entry.

Register with::

    from src.cli.commands.kb_stats import register
    register(subparsers)

and invoke as::

    kb-stats [--window 7d] [--json] [--stale-window 30d] [--top 10]
    kb stats [--window 7d] [--group-by task_type] [--top 10] [--json]
    kb export [--format jsonl] [--window 7d] [--out PATH]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ENTRY_TYPES: Tuple[str, ...] = ("failure", "success_pattern", "fact")

DEFAULT_WINDOW = "7d"
DEFAULT_STALE_WINDOW = "30d"
DEFAULT_TOP_N = 10
NEAR_DUP_THRESHOLD = 0.85
REUSE_CANDIDATE_THRESHOLD = 20
DEFAULT_GROUP_BY = "task_type"
DEFAULT_EXPORT_FORMAT = "jsonl"
EXPORT_FORMATS: Tuple[str, ...] = ("jsonl", "json")

COLD_START_THRESHOLD = 50
RETRIEVAL_LOG_NAME = "retrieval_log.jsonl"

_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# --------------------------------------------------------------------------- #
# window parsing
# --------------------------------------------------------------------------- #
def parse_window(value: str) -> timedelta:
    """Parse a human window such as ``7d``, ``24h``, ``30m`` or ``1w``."""
    text = (value or "").strip().lower()
    if not text:
        raise ValueError("empty window")
    if text[-1] in _UNIT_SECONDS:
        unit, number = text[-1], text[:-1]
    else:
        unit, number = "d", text
    try:
        amount = float(number)
    except ValueError as exc:  # pragma: no cover - argparse surfaces this
