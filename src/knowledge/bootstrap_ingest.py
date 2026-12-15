"""
bootstrap_ingest.py
===================

Seed the empty knowledge base from *successful* task traces rather than waiting
for failures to accumulate.

`mine_success_patterns(task_store, min_support=5)` walks the ~581 daily task
records, groups them by the triple

    (task_type, tool_sequence, prompt_template_hash)

and emits a `playbook` entry for every combination that

  * occurred at least `min_support` times, and
  * succeeded on **100%** of its occurrences.

Each emitted entry carries the canonical parameter set, mean/median duration,
token cost, and the exact argument shapes that worked.  The module is also a
cron worker: `register_cron_job()` installs the nightly `0 3 * * *` schedule and
`run_nightly()` appends the mined playbooks to `knowledge/playbooks.jsonl`,
bumping `confidence` on repeat occurrences and decaying it 5% per unused month.

Bootstrap ingestion
-------------------
`ingest_ledger()` is the one-shot seeder for the currently-empty knowledge base.
It performs a **single pass** over today's 966 ledger tasks, groups them by
`task_type`, drops every cluster that occurs fewer than `--min-occurrences`
times (default 3), and writes one JSON knowledge entry per surviving cluster to
`data/knowledge/*.json`:

    {
      "id":               "kb-<sha1>",
      "key":              "task_type:<task_type>",
      "task_type":        "<canonical task_type>",
      "procedure":        {"tool_sequence": [...], "prompt_skeleton": "..."},
      "cost_profile":     {"median_latency_ms": ..., "median_token_cost": ...},
      "source_task_ids":  [...],
      "confidence":       0.0-1.0,
      "created_at":       "<iso8601 utc>"
    }

The tool sequence is the modal (most common) sequence for the cluster, the cost
figures are medians, and the prompt skeleton is derived from the highest-scoring
run in the cluster with literal values masked out.

Usage
-----
    python bootstrap_ingest.py --nightly          # what cron runs
    python bootstrap_ingest.py --install-cron     # register 0 3 * * *
    python bootstrap_ingest.py --mine --dry-run   # inspect only

    kb ingest --source ledger --since 7d --min-occurrences 3
    python bootstrap_ingest.py ingest --source ledger --since 7d --min-occurrences 3
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "PLAYBOOK_PATH",
    "CRON_SCHEDULE",
    "CRON_MARKER",
    "MIN_SUPPORT",
    "KNOWLEDGE_DIR",
    "LEDGER_SOURCE",
    "INGEST_DEFAULTS",
    "mine_success_patterns",
    "run_nightly",
    "register_cron_job",
    "unregister_cron_job",
    "load_playbooks",
    "ingest_ledger",
    "build_knowledge_entry",
    "write_knowledge_entries",
    "parse_since",
    "PlaybookEntry",
    "TaskRecord",
]

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

#: Append target for mined playbooks (one JSON object per line).
PLAYBOOK