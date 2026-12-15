```python
#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) lifecycle management.

The knowledge base is currently empty and has no operational interface; this
module adds one.  Every subcommand is backed by the same SQLite index used by
the Success Pattern Distiller, so query latency stays constant as the KB grows.

Subcommands
-----------
kb stats     [--json]
             Reports the health of the knowledge base:
               * total entry count,
               * entries grouped by source,
               * average confidence across all entries,
               * the oldest and the newest entry,
               * the retrieval hit rate over the last 7 days (share of queries
                 that returned at least one entry).
kb seed      --from-traces [--window 30d]
             Manually triggers the Success Pattern Distiller over the trailing
             window of task traces (default ``30d``), turning recurring
             successful patterns into KB entries.
kb query     "<natural language>" [--top-k 5] [--json]
             Prints the entries that best match the query together with their
             confidence and the source trace ids behind them -- the primary
             tool for debugging retrieval.
kb promote   <id> [--confidence C]
             Manually adjusts an entry's confidence upward and marks it as
             human-verified.
kb retire    <id> [--confidence C] [--reason TEXT]
             Manually adjusts an entry's confidence downward and marks it as
             human-verified (retired) so it drops out of retrieval.
kb prune     [--below-confidence 0.3] [--older-than 90d] [--dry-run]
             Archives stale, low-confidence entries so that retrieval quality
             does not decay as the store grows.
kb export    [--format jsonl] [--out PATH]
             Renders the whole knowledge base for backup (JSON Lines by
             default) or for review.
kb import    <file> [--format jsonl]
             Loads an exported file, used both for backup restore and for
             promoting a curated KB across environments.

All persistence goes through the shared ``KnowledgeStore`` implemented in
``src/knowledge/store.py`` (list / get / upsert / delete / search), so the
agents and the dashboard read exactly the same view of the knowledge base, and
all reads/writes are served from the SQLite index shared with the distiller.
A local fallback is used when that module is not importable.

Exit codes
----------
0  success
1  usage / runtime error (missing entry, unreadable traces, bad confidence, ...)
2  `kb stats` coverage floor violated
3  `kb query` found no match above the confidence floor
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Shared store bootstrap (src/knowledge/store.py)
# --------------------------------------------------------------------------- #

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

try:  # pragma: no cover - thin re-export shim
    from knowledge.store import (  # type: ignore
        KnowledgeEntry,  # noqa: F401
```