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
kb distill   [--since 7d|30d|all] [--threshold 0.82] [--min-support 3]
             [--dry-run] [--json]
             Mines ``data/kb/tasks.jsonl`` for recurring task patterns and
             distils them into reusable knowledge.  Task signatures are
             embedded and clustered by cosine similarity (default threshold
             0.82); every cluster whose successful-run count reaches the
             support floor (default ``n >= 3``) yields one distilled entry
             containing:
               * a canonical prompt template (the medoid signature, with
                 volatile slots -- ids, timestamps, paths -- normalised),
               * the tool sequence that succeeded most often,
               * the average cost and latency observed across the cluster,
               * a ``proven approach`` tag.
             Distilled entries are appended to ``data/kb/patterns.jsonl``
             with provenance back to the source task ids (``source_tasks``),
             the cluster centroid, and the similarity threshold used.
             ``--dry-run`` prints the entries that *would* be written and
             leaves the store untouched, so the nightly distillation can be
             reviewed before commit; ``--since 7d`` restricts mining to the
             trailing window.
kb stats     Report entry count, average confidence, staleness, duplicate
             rate and coverage by task type.  For distilled patterns it also
             reports cluster coverage (share of task signatures that belong
             to a cluster with at least one distilled pattern) and the hit
             rate (share of recent tasks served from a proven approach).
             Exits non-zero when the coverage of any high-volume task type
             falls below the configured floor (default 50 %).

Nightly cron
------------
The distillation pass is intended to run nightly, after the log-rotation
job and before the morning report::

    # m / h dom mon dow  user   command
    0  2  *   *   *     agent  kb distill --since 1d >> /var/log/kb/distill.log 2>&1
    30 2  *   *   *     agent  kb stats --json >> /var/log/kb/stats.log 2>&1

The nightly invocation is deliberately *not* ``--dry-run``: it commits the
patterns produced by the trailing day, while ``kb distill --dry-run
--since 7d`` remains available for a weekly human review of the accumulated
candidate patterns.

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
```