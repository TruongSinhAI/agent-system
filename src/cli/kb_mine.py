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
DEFAULT