```python
#!/usr/bin/env python3
"""Knowledge-base writer + backfill for the agent runtime.

Two responsibilities live in this module:

1. **Runtime writer** -- ``KnowledgeBase.ingest(outcome)`` is called from the
   task runner's ``finally`` block after every task.  It serializes a single
   structured entry::

       {
         task_type, input_signature, plan, steps, tool_calls,
         output_hash, rubric_score, latency, cost, tags
       }

   Entries are *deduplicated* by a normalized signature built from
   ``sorted(tool-call sequence) + task_type + input hash``.  Repeated task
   types therefore collapse onto one row that accumulates counters
   (``seen_count``, ``avg_score``, ``avg_latency``, ``total_cost``, ...)
   instead of producing hundreds of near-identical rows.

2. **Backfill** -- ``python scripts/backfill_kb.py --days 30`` (or
   ``python scripts/backfill_knowledge.py --days 30``) seeds the same store
   from existing task logs, and additionally clusters historical traces by
   ``task_class`` to synthesize ~10-20 canonical playbook entries so the
   store is never cold-started from zero.

The clustering + synthesis logic below is the same logic the runtime capture
hook uses when a task completes; the backfill path simply runs it over
historical traces.

Usage::

    from scripts.backfill_kb import KnowledgeBase, TaskOutcome

    kb = KnowledgeBase()
    ...
    try:
        result = run_task(...)
    finally:
        kb.ingest(TaskOutcome.from_runner(result))

    python scripts/backfill_kb.py --days 30 --commit
    python scripts/backfill_knowledge.py --traces-dir .agent/traces --limit 288 --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Configuration
