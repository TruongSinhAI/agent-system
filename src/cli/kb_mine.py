```python
#!/usr/bin/env python3
"""
kb-mine -- mine task traces for knowledge-base candidates.

Usage:
    agent kb mine [--since 7d] [--min-support 3] [--dry-run] [--commit]
    agent kb list [--format json|md] [--limit N]
    agent kb promote <id> --to prompts/templates/
    agent kb stats
    kb-mine mine [--days 30] [--min-count 3] [--format json|md] [--write]

`agent kb mine` scans the task log, clusters successful traces by normalized
task signature (Levenshtein similarity or token-set Jaccard > 0.8), prints a
ranked table of candidate patterns with support count and average cost, and
writes the accepted ones to the KB via `--commit` (or previews them with
`--dry-run`).

The legacy `kb-mine mine` entry point is preserved: it reports

  (a) top recurring task patterns  -- count, median/p95 latency, success mix
  (b) friction patterns            -- one signature with >= 2 distinct
                                      failure/degradation reasons
                                      (candidate for a dedicated tool or a
                                      prompt fix)
  (c) dead patterns                -- signatures that succeeded once and
                                      never recurred (candidate for deletion
                                      or automation)

With `--write`, every qualifying pattern is materialised as a knowledge base
entry carrying the fastest *verified* strategy for that signature.

`agent kb stats` is wired into the startup banner so the KB's health is
visible on every interactive session start.

Every run appends a one-line summary to `logs/kb_mine_report.log` so the
trend stays trackable; `--install-cron` wires the run into a nightly cron.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DEFAULT_TRACE_GLOBS = (
    "traces/*.jsonl",
    "traces/*.json",
    "logs/traces/*.jsonl",
)
DEFAULT_KB_DIR = "kb/entries"
DEFAULT_LOG_PATH = "logs/kb_mine_report.log"
DEFAULT_DAYS = 30
DEFAULT_MIN_COUNT = 3
FRICTION_MIN_REASONS = 2          # distinct failure/degradation reasons
DEAD_SUCCESS_COUNT = 1            # "succeeded exactly once"
DEAD_IDLE_DAYS = 3                # ... and has been idle for this long
CRON_HOUR = 2
CRON_MINUTE = 30
CRON_TAG = "# kb-mine nightly"

# --- new `agent kb` defaults ---------------------------------------------
DEFAULT_SINCE = "7d"              # window for `agent kb mine`
DEFAULT_MIN_SUPPORT = 3           # support floor for candidate patterns
CLUSTER_THRESHOLD = 0.8           # Levenshtein *and* Jaccard must exceed
DEFAULT_PROMOTE_TARGET = "prompts/templates/"
BANNER_TOP_N = 10                 # `agent kb stats` top-reused list

OK_STATUSES = {"ok", "success", "succeeded", "pass", "passed", "done",
               "complete", "completed"}
FAIL_STATUSES = {"error", "fail", "failed", "failure", "timeout", "timed_out",
                 "cancelled", "canceled", "abort", "aborted", "crash"}
DEGRADE_STATUSES = {"degraded", "partial", "retry", "retried", "fallback",
                    "warn", "warning", "flaky"}

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------

@dataclass
class Trace:
    signature: str
    raw_task: str
    status: str
    ts: datetime
    latency_ms: float
    cost: float
    reasons: List[str] = field(default_factory=list)
    trace_id: str = ""


@dataclass
class Pattern:
    signature: str
    members: List[Trace]
    support: int
    avg_cost: float
    median_latency_ms: float
    p95_latency_ms: float
    ok: int
    failed: int
    degraded: int
    friction_reasons: List[str] = field(default_factory=list)
    last_seen: Optional[datetime] = None

    @property
    def success_rate(self) -> float:
        return (self.ok / self.support) if self.support else 0.0


@dataclass
class KBEntry:
    entry_id: str
    signature: str
    strategy: str
    support: int
    avg_cost: float
    hit_count: int = 0
    created_at: str = ""
    promoted_to: Optional[str] = None
    provenance: str = "kb-mine"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.entry_id,
            "signature": self.signature,
            "strategy": self.strategy,
            "support": self.support,
            "avg_cost": round(self.avg_cost, 4),
            "hit_count": self.hit_count,
            "created_at": self.created_at,
            "promoted_to": self.promoted_to,
            "provenance": self.provenance,
        }


# --------------------------------------------------------------------------
# signature normalisation + clustering
# --------------------------------------------------------------------------

def normalize_signature(task: str) -> str:
    """Lowercase, strip ids/paths/numbers, collapse whitespace and punctuation."""
    text = (task or "").strip().lower()
    text = re.sub(r"0x[0-9a-f]+", " <hex>", text)
    text = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                  " <uuid>", text)
    text = re.sub(r"\b\d+(\.\d+)?\b", " <n>", text)
    text = re.sub(r"[\"'`]", "", text)
    text = re.sub(r"[^\w\s<>/._-]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
       