```python
#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) maintenance for the task agent.

Subcommands
-----------
kb stats     [--json]
             Reports the health of the knowledge base:
               * total entry count and growth/day (new entries per day over
                 the trailing window),
               * the top 10 most-retrieved entries (by retrieval counter),
               * the retrieval hit rate (share of queries that returned at
                 least one entry),
               * a zero-hit query log: the queries that matched nothing,
                 which is the primary signal for missing knowledge.
kb promote   --task-type <t> [--min-count 5]
             Scans the task logs for the given task type, groups runs by
             (intent, tool sequence) and keeps every group whose occurrence
             count reaches the floor (default ``n >= 5``).  Each surviving
             group is consolidated into a single playbook entry -- canonical
             prompt template, the shared tool sequence, observed cost and
             latency -- and written to ``knowledge/playbooks/<slug>.md`` so
             it is reviewable in the repository and loadable by the agents.
kb lint      [--dup-threshold 0.95] [--stale-days 30] [--json]
             Audits the store for three classes of rot:
               * duplicates: pairs of entries whose signatures exceed the
                 cosine-similarity threshold (default 0.95),
               * contradictions: entries sharing a signature but carrying
                 conflicting parameters,
               * stale entries: entries not retrieved in the last
                 ``--stale-days`` days (default 30).
kb export    [--format markdown] [--out PATH]
             Renders the whole knowledge base as human-readable
             documentation (Markdown by default) for review, onboarding and
             the published handbook.
kb seed      --from-history --days 30
             Backfills knowledge entries by mining historical task logs.
kb list      [--sort success_count|last_used] [--kind ...] [--limit N]
             Lists stored entries, newest/most-used first.
kb show      <id>
             Prints one entry (including its rendered playbook, if any).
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

Nightly cron
------------
``kb lint`` and ``kb promote`` run nightly, after the log-rotation job and
before the morning report; both append to the daily digest::

    # m / h dom mon dow  user   command
    0  2  *   *   *     agent  kb distill --since 1d >> /var/log/kb/distill.log 2>&1
    10 2  *   *   *     agent  kb lint --json >> /var/log/kb/digest.jsonl 2>&1
    20 2  *   *   *     agent  kb promote --task-type all --min-count 5 \
                             --digest /var/log/kb/digest.jsonl 2>&1
    30 2  *   *   *     agent  kb stats --json >> /var/log/kb/stats.log 2>&1

The nightly invocation is deliberately *not* ``--dry-run``: it commits the
patterns produced by the trailing day, while ``kb distill --dry-run
--since 7d`` remains available for a weekly human review of the accumulated
candidate patterns.  The ``kb lint`` report and the playbooks promoted each
night are both appended to the same daily digest
(``/var/log/kb/digest.jsonl``), one JSON object per line, so the morning
report can quote rot findings and newly promoted playbooks side by side.

All persistence goes through the shared ``KnowledgeStore`` implemented in
``src/knowledge/store.py`` (list / get / upsert / delete / search), so the
agents and the dashboard read exactly the same view of the knowledge base.
A local fallback is used when that module is not importable.

Exit codes
----------
0  success
1  usage / runtime error (missing entry, unreadable logs, bad confidence, ...)
2  `kb stats` coverage floor violated
3  `kb lint` found duplicates or contradictions above the configured floors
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