```python
"""Weekly PatternMiner agent.

Clusters the trailing window of successful task traces by *task type* and
*parameter signature*, looks for tool-call orderings that repeat across at
least ``MIN_SEQUENCE_COUNT`` tasks, and emits each repeatable ordering as a
candidate knowledge entry (a "proposal") under ``knowledge/proposals/``.

Every proposal carries a diff-style preview of the markdown that would be
promoted, so a human can review it before it becomes knowledge.  Proposals are
resolved with the knowledge-base CLI::

    kb accept <proposal-id>
    kb reject <proposal-id> --reason "one-off migration, not repeatable"

Rejections are appended to ``knowledge/rejections.jsonl`` and are honoured on
every subsequent run: a signature that has already been rejected is never
re-proposed unless the rejection is removed.

Usage::

    python -m src.agents.pattern_miner mine --window 7d
    python -m src.agents.pattern_miner accept prop-foo-bar-1a2b3c4d
    python -m src.agents.pattern_miner reject prop-foo-bar-1a2b3c4d --reason "..."

Side effects:
  * writes one markdown proposal per detected pattern under
    ``knowledge/proposals/``
  * appends a human-readable digest to ``reports/weekly_digest.md``
  * registers/refreshes the weekly cron entry (``0 6 * * 1``) in the
    existing scheduler config

Only successful records participate: failures carry no trustworthy
plan_sequence or cost signal and would bias both the modal plan and the
median latency/token figures.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]

RECORDS_PATH = REPO_ROOT / "data" / "task_records.jsonl"
PROPOSALS_DIR = REPO_ROOT / "knowledge" / "proposals"
REJECTIONS_PATH = REPO_ROOT / "knowledge" / "rejections.jsonl"
DIGEST_PATH = REPO_ROOT / "reports" / "weekly_digest.md"
SCHEDULER_CONFIG = REPO_ROOT / "config" / "scheduler.yaml"

MIN_SEQUENCE_COUNT = 5
MIN_CLUSTER_COUNT = 10
TOP_INTENTS_IN_DIGEST = 5

WINDOW_ALIASES = {
    "1d": timedelta(days=1),
    "7d": timedelta(days=7),
    "14d": timedelta(days=14),
    "30d": timedelta(days=30),
}

CRON_EXPRESSION = "0 6 * * 1"
SCHEDULE_JOB_NAME = "pattern_miner.weekly"

PROPOSAL_STATUS_PENDING = "pending"
PROPOSAL_STATUS_ACCEPTED = "accepted"
PROPOSAL_STATUS_REJECTED = "rejected"


# --------------------------------------------------------------------------
# Window parsing
# --------------------------------------------------------------------------


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as ``7d`` / ``12h`` into a timedelta."""
    spec = (spec or "").strip().lower()
    if spec in WINDOW_ALIASES:
        return WINDOW_ALIASES[spec]
    if len(spec) >= 2 and spec[-1] in "dhmw":
        try:
            amount = int(spec[:-1])
        except ValueError as exc:  # pragma: no cover - defensive
            raise ValueError(f"unparseable window: {spec!r}") from exc
        unit = {"d": "days", "h": "hours", "w": "weeks", "m": "minutes"}[spec[-1]]
        return timedelta(**{unit: amount})
    raise ValueError(f"unparseable window: {spec!r} (expected e.g. '7d')")


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    intent_signature: str
