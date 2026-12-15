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

Usage
-----
    python bootstrap_ingest.py --nightly          # what cron runs
    python bootstrap_ingest.py --install-cron     # register 0 3 * * *
    python bootstrap_ingest.py --mine --dry-run   # inspect only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "PLAYBOOK_PATH",
    "CRON_SCHEDULE",
    "CRON_MARKER",
    "MIN_SUPPORT",
    "mine_success_patterns",
    "run_nightly",
    "register_cron_job",
    "unregister_cron_job",
    "load_playbooks",
    "PlaybookEntry",
    "TaskRecord",
]

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

#: Append target for mined playbooks (one JSON object per line).
PLAYBOOK_PATH = Path(os.environ.get("PLAYBOOK_PATH", "knowledge/playbooks.jsonl"))

#: Nightly schedule: 03:00 every day.
CRON_SCHEDULE = os.environ.get("