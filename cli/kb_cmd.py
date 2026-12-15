#!/usr/bin/env python3
"""kb — first-class knowledge-base CLI and retrieval layer.

Subcommands
-----------
  kb search <query>        Hybrid (semantic + keyword) search; top-5 hits with confidence.
  kb stats                 Entry count, growth rate, top-10 intents, stale entries.
  kb promote <id>          Promote an entry to first-class status.
  kb retire <id>           Retire an entry (excluded from retrieval).
  kb export --format jsonl Dump the knowledge base as JSON Lines.
  kb plan <query>          Task planner, with retrieved entries injected as
                           "prior successful runs for this intent".

Storage is a JSONL file (default ``$KB_HOME/entries.jsonl``) so the store stays
diffable, append-friendly, and exportable without a database.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_HOME = Path(os.environ.get("KB_HOME", Path.home() / ".kb"))
ENTRIES_PATH = KB_HOME / "entries.jsonl"

SEMANTIC_WEIGHT = 0.60
KEYWORD_WEIGHT = 0.40
TOP_K = 5
STALE_DAYS = 90
EMBED_DIM = 256

STOPWORDS = frozenset(
    """a an and are as at be but by for from had has have how i if in into is it
    its of on or so that the their then there these they this to was we were what
    when where which who will with you your""".split()
)

STATUS_ACTIVE = "active"
STATUS_PROMOTED = "promoted"
STATUS_RETIRED = "retired"
STATUSES = (STATUS_ACTIVE, STATUS_PROMOTED, STATUS_RETIRED)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: str | None) -> datetime:
    if not value:
        return _now()
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return _now()


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #


@dataclass
class KBEntry:
    """One recorded piece of operational knowledge."""

    id: str
    intent: str
    query: str
    plan: list[str] = field(default_factory=list)
    outcome: str = ""
    confidence: float = 0.5
    status: str = STATUS_ACTIVE
    tags: list[str] = field(default_factory=list)
    uses: int = 0
    successes: int = 0
    created_at: str = field(default_factory=lambda: _now().isoformat())
    updated_at: str = field(default_factory=lambda: _now().isoformat())
    last_used_at: str | None = None

    # -- helpers ------------------------------------------------------------ #

    def text(self) -> str:
        """Concatenated retrieval surface for this entry."""
        return " ".join(
            filter(None, [self.intent, self.query, " ".join(self.plan), self.outcome])
        )

    def age_days(self, now: datetime | None = None) -> float:
        return (_now_or(now) - _parse_ts(self.created_at)).total_seconds() / 86400.0

    def idle_days(self, now: datetime | None = None) -> float:
        ref = _parse_ts(self.last_used_at) if self.last_used_at else _parse_ts(self.created_at)
        return (_now_or(now) - ref).total_seconds() / 86400.0

    def touch(self, success: bool | None = None) -> None:
        self.uses += 1
        if success is True:
            self.successes += 1
        elif success is False:
