```python
#!/usr/bin/env python3
"""
kb-mine -- mine task traces for knowledge-base candidates.

Usage:
    agent kb mine [--since 7d] [--min-support 3] [--dry-run] [--commit]
    agent kb list [--format json|md] [--limit N]
    agent kb promote <id> --to prompts/templates/
    agent kb stats
    kb mine [--window 7d] [--min-frequency 5] [--min-score 0.8]
    kb stats
    kb-mine mine [--days 30] [--min-count 3] [--format json|md] [--write]
    kb-mine --since 7d --min-count 3 --out knowledge/entries/
             [--dry-run] [--promote]

`agent kb mine` scans the task log, clusters successful traces by normalized
task signature (Levenshtein similarity or token-set Jaccard > 0.8), prints a
ranked table of candidate patterns with support count and average cost, and
writes the accepted ones to the KB via `--commit` (or previews them with
`--dry-run`).

`kb mine` is the playbook-mining entry point. It clusters *ingested KB
records* by `task_type` plus tool-trace similarity (>= `--min-score`, default
0.8), ranks the resulting clusters by frequency and outcome quality, and emits
one reusable playbook per surviving cluster to `knowledge/playbooks/*.md`.
Each playbook carries:

  * trigger conditions   -- task_type, signature, precondition hints
  * the exact tool sequence (deduplicated, order-preserving, with arg shapes)
  * the expected output shape (observed key/type union across members)
  * observed p50 / p95 latency for the cluster

Clusters below `--min-frequency` or below the outcome-quality score floor are
reported but not written. `--window` bounds the scan to the trailing window
(`30m`, `12h`, `7d`, `4w`, ...).

`kb stats` reports KB health in one screen: total entry count, growth rate
(entries/day over the trailing window), the top-10 clusters by frequency, and
the coverage percentage of *today's* traffic that matched an existing
playbook.

`kb-mine --since ... --min-count ... --out ...` is the entry-materialising
command. It groups task logs by normalized signature -- the hash of the
canonical prompt template combined with the deduplicated tool sequence --
drops every signature seen fewer than `--min-count` times, and for each
survivor emits one knowledge entry containing:

  * the canonical prompt template (modal prompt for the signature)
  * the successful tool sequence (order-preserving, deduplicated)
  * median latency across the successful members
  * a `confidence` score = success_count / total_count

`--dry-run` prints the candidate entries without touching the filesystem;
`--promote` writes them to `--out` (default `knowledge/entries/`), one JSON
file per signature, keyed by signature hash so re-runs are idempotent.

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
The daily scheduler additionally runs the entry-materialising command at
03:00 (`--install-daily-cron`), so the KB grows automatically instead of
staying at 0.

"""

from __future__ import annotations

import argparse
import hashlib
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

# --- entry-materialising command defaults --------------------------------
DEFAULT_OUT_DIR = "knowledge/entries"
DEFAULT_ENTRY_MIN_COUNT = 3
ENTRY_ID_PREFIX = "kb-entry"

# --- daily scheduler (03:00) ---------------------------------------------
DAILY_CRON_HOUR = 3
DAILY_CRON_MINUTE = 0
DAILY_CRON_TAG = "# kb-mine daily entries"
DAILY_CRON_ARGS = "--promote"


# --------------------------------------------------------------------------
# signature normalisation
# --------------------------------------------------------------------------

_TEMPLATE_VAR_RE = re.compile(r"\{\{?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}?\}")
_WS_RE = re.compile(r"\s+")


def normalize_prompt(prompt: str) -> str:
    """Collapse a prompt to a canonical template: variables -> $1..$n, ws -> ' '."""
    if not prompt:
        return ""
    text = _WS_RE.sub(" ", prompt.strip())
    return _TEMPLATE_VAR_RE.sub(lambda m: "$" + m.group(1), text)


def normalize_tool_sequence(tools: Sequence[str]) -> Tuple[str, ...]:
    """Deduplicate a tool trace while preserving first-seen order."""
    seen: List[str] = []
    index: Dict[str, int] = {}
    for tool in tools:
        name = str(tool).strip()
        if not name:
            continue
        if name not in index:
            index[name] = len(seen)
            seen.append(name)
    return tuple(seen)


def signature_hash(prompt_template: str, tool_sequence: Sequence[str]) -> str:
