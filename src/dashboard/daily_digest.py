#!/usr/bin/env python3
"""
report daily -- daily operations digest + dashboard widget.

Renders, for a single day (default: yesterday, or today with --today):

  * tasks completed, with a 7-day sparkline
  * p50 / p95 task latency
  * cost per task
  * retry rate
  * quality-score distribution histogram
  * near-miss count
  * knowledge-base growth (new / promoted / pruned)
  * top 5 most-repeated task intents      -> automation candidates
  * top 5 tasks by cumulative time spent  -> dedicated-agent / cache candidates

Output is a terminal table plus a standalone HTML digest written to
``reports/digest-YYYY-MM-DD.html``.

``--schedule`` installs (or inspects / removes) a crontab entry so the
digest is generated and delivered every day.

``report digest`` emits the machine-readable daily digest (markdown or
JSON) containing task volume with a 7-day trend, latency p50/p95/p99,
token cost per task and total, top-10 recurring intents, the verified /
unverified split, KB entries added/merged today, and a
``compounding_index`` = (tasks that retrieved a KB match) / (total tasks).
It is scheduled for 23:59 daily and appends each run to
``reports/digest.log``.

``report digest --html`` (default renderer) writes a five-panel HTML
widget to ``reports/digest-YYYY-MM-DD.html``:

  1. volume + success / unverified / failed split
  2. p50 / p95 duration and token cost per task-type signature
  3. top 5 signatures by KB hit rate
  4. "blind spot" list -- the 10 most frequent signatures with zero KB entries
  5. week-over-week delta table

and prints a 5-line summary to stdout.  ``--schedule`` installs the same
23:59 crontab entry.

Usage
-----
    report daily                         # terminal table for yesterday
    report daily --today --html          # + write HTML digest
    report daily --out reports/ --open
    report daily --widget                # compact dashboard widget only
    report daily --schedule "0 7 * * *"  # install cron job
    report daily --schedule-status
    report daily --schedule-remove

    report digest                        # markdown digest for yesterday
    report digest --format json          # JSON digest on stdout
    report digest --today --out reports/ # write file + append to log
    report digest --html                 # five-panel HTML widget
    report digest --schedule             # install 23:59 cron job
    report digest --schedule-status
    report digest --schedule-remove

Data is read from JSONL event files (``$AGENT_HOME/data/*.jsonl`` by
default).  See ``EventStore`` for the expected record schema; a
``--demo`` flag generates synthetic data so the renderer can be exercised
without a live store.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import statistics
import subprocess
import sys
import textwrap
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

APP = "report"
CRON_MARKER = "# agent-daily-report"
SPARK_RAMP = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
QUALITY_BINS = 10

# --------------------------------------------------------------------------
# Digest configuration
# --------------------------------------------------------------------------

DIGEST_MARKER = "# agent-daily-digest"
DIGEST_CRON = "59 23 * * *"          # 23:59 every day
DIGEST_LOG = "reports/digest.log"
DIGEST_TREND_DAYS = 7
DIGEST_TOP_INTENTS = 10

# Five-panel HTML widget knobs.
DIGEST_PANEL_COUNT = 5
DIGEST_TOP_KB_SIGNATURES = 5
DIGEST_BLIND_SPOT_COUNT = 10
DIGEST_WOW_DAYS = 7
DIGEST_SUMMARY_LINES = 5
DIGEST_HTML_NAME = "digest-{day}.html"

# --------------------------------------------------------------------------
# Digest statistics
# --------------------------------------------------------------------------


@dataclass
class SignatureStats:
    """Aggregates for one task-type signature (tool + normalized intent)."""

    signature: str
    count: int = 0
    durations: List[float] = field(default_factory=list)
    tokens: List[int] = field(default_factory=list)
    kb_hits: int = 0
    success: int = 0
    unverified: int = 0
    failed: int = 0

    @property
    def p50(self) -> float:
        return statistics.median(self.durations) if self.durations else 0.0

    @property
    def p95(self) -> float:
        if not self.durations:
            return 0.0
        ordered = sorted(self.durations)
        idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
        return ordered[idx]

    @property
    def mean_tokens(self) -> float:
        return statistics.fmean(self.tokens) if self.tokens else 0.0

    @property
    def kb_hit_rate(self) -> float:
        return (self.kb_hits / self.count) if self.count else 0.0


@dataclass
class DigestStats:
    """Everything the five-panel widget needs for a single day."""

    day: date
    total: int = 0
    success: int = 0
    unverified: int = 0
    failed: int = 0
    signatures: Dict[str, SignatureStats] = field(default_factory=dict)
    previous_total: int = 0
    previous_success: int = 0
    previous_failed: int = 0
    previous_p50: float = 0.0
    previous_p95: float = 0.0
    previous_cost: float = 0.0

    @property
    def split(self) -> Tuple[int, int, int]:
        return (self.success, self.unverified, self.failed)

    def top_by_kb(self, n: int = DIGEST_TOP_KB_SIGNATURES) -> List[SignatureStats]:
        ranked = [s for s in self.signatures.values() if s.count]
        ranked.sort(key=lambda s: (s.kb_hit_rate, s.count), reverse=True)
        return ranked[:n]

    def blind_spots(self, n: int = DIGEST_BLIND_SPOT_COUNT) -> List[SignatureStats]:
        ranked = [s for s in self.signatures.values() if s.kb_hits == 0]
        ranked.sort(key=lambda s: s.count, reverse=True)
        return ranked[:n]

    def signatures_by_volume(self, n: int) -> List[SignatureStats]:
        ranked = sorted(self.signatures.values(), key=lambda s: s.count, reverse=True)
        return ranked[:n]

    def wow_deltas(self) -> List[Tuple[str, float, float, float]]:
        """(metric, today, last-week, delta) rows for panel 5."""
        cost = sum(s.mean_tokens for s in self.signatures.values())
        rows = [
            ("tasks", float(self.total), float(self.previous_total)),
            ("success", float(self.success