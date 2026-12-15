```python
#!/usr/bin/env python3
"""
reflection_agent.py — nightly reflection agent.

Schedule (cron):
    0 3 * * *   cd /srv/agent && /usr/bin/env python3 reflection_agent.py >> logs/reflection.log 2>&1

What it does, once per night, over the day's task traces (~270/day):

  1. Clusters the day's traces by `task_type` x `quality_score` band.
  2. Identifies bottom-quartile performers (worst clusters) and the
     highest-value repeated action patterns (by support x mean quality).
  3. For every cluster, drafts candidate KB entries and rule proposals.
  4. Writes a dated digest to `reports/reflection_YYYY-MM-DD.md` with three
     sections:
        - What worked (promote)
        - What struggled (fix)
        - Proposed rule changes (await approval)

Approval gate
-------------
Nothing this agent drafts ever becomes active. Every draft is appended to
`knowledge/pending.jsonl` with `status: "pending"` and is inert until a human
runs:

    kb approve <id>

`kb approve` is the only writer that promotes a pending record into
`knowledge/active.jsonl`. This module never writes to `active.jsonl`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

CRON_SCHEDULE = "0 3 * * *"

TRACES_DIR = Path(os.environ.get("TRACES_DIR", "traces"))
REPORTS_DIR = Path(os.environ.get("REPORTS_DIR", "reports"))
KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge"))
PENDING_FILE = KNOWLEDGE_DIR / "pending.jsonl"
ACTIVE_FILE = KNOWLEDGE_DIR / "active.jsonl"  # read-only for this agent

EXPECTED_TRACES_PER_DAY = 270  # soft sanity check, warns but does not