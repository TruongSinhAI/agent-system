```python
#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) maintenance for the task agent.

Subcommands
-----------
kb seed      --from-history --days 30
             Backfills knowledge entries by mining historical task logs.
kb list      [--sort success_count|last_used] [--kind ...] [--limit N]
             Lists stored entries, newest/most-used first.
kb show      <id>
             Prints one entry (including its rendered playbook, if any).
kb promote   <id> --to playbook
             Converts a captured recipe into an executable playbook.
kb prune     [--stale-days 90]
             Archives low-value entries (stale and/or weakly supported).
kb stats     Report entry count, average confidence, staleness, duplicate
             rate and coverage by task type.  Exits non-zero when the
             coverage of any high-volume task type falls below the
             configured floor (default 50 %).

All persistence goes through the shared ``KnowledgeStore`` implemented in
``src/knowledge/store.py`` (list / get / upsert / delete / search), so the
agents and the dashboard read exactly the same view of the knowledge base.
A local fallback is used when that module is not importable.

Exit codes
----------
0  success
1  usage / runtime error (missing entry, unreadable logs, bad confidence, ...)
2  `kb stats` coverage floor violated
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
        KnowledgeEntry,  # noqa: F40