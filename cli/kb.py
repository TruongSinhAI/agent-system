"""kb.py — Knowledge Base CLI and Task Planner Integration

Provides the `agent kb` command group used to seed, retrieve, curate and
measure a local knowledge base, plus the hook that surfaces knowledge
utilization in the daily report.

CLI surface:

    kb add <key> --content <text> [--tags a,b] [--confidence F]
                                 create or update a single entry; re-adding an
                                 existing key merges tags and bumps the version
    kb search <query> [--limit N]
                                 hybrid BM25 + hashing-embedding lookup, ranked
                                 by a blended score with recency tiebreak
    kb list [--sort hit_count|recency] [--limit N] [--include-retired]
                                 tabular listing of the corpus
    kb promote <id>              raise an entry's confidence above the
                                 auto-inject threshold so the task planner pulls
                                 it into new plans without an explicit query
    kb retire <id>               soft-delete an entry (history is preserved so
                                 hit statistics stay honest)
    kb stats [--json]            entries, total hits, hit rate and the count of
                                 stale entries unused for >30 days

`kb stats` output is also rendered as a section of the daily report via
`kb_daily_report_section()` / `install_daily_report()`, so knowledge
utilization is visible without an operator remembering to run the CLI.

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints), so the surface is reachable as
`agent kb <subcommand>`.

The task planner consumes the store through `KnowledgeBase.auto_inject()`,
which returns promoted (high-confidence) entries plus the best hybrid matches
for the current task description.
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
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

KB_PATH_ENV = "AGENT_KB_PATH"
DEFAULT_KB_PATH = os