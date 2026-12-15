```python
"""Knowledge promotion pipeline.

Turns raw, ephemeral knowledge entries into durable, auditable rules.

Pipeline
--------
1. Load knowledge entries + verifier task records.
2. Cluster entries (tag overlap union embedding similarity).
3. For every cluster with ``>= --min-support`` distinct supporting tasks,
   compute a confidence score from the verifier ``quality_score``
   distribution of those tasks.
4. Clusters above ``--min-confidence`` are compiled into candidate rule
   text and written to ``rules/candidates/*.md`` with frontmatter::

       support: 7
       confidence: 0.86
       promoted_from: [task-1, task-2]
       status: pending

5. A candidate only becomes *active* once a human flips ``status: pending``
   to ``status: approved`` (``--approve`` / manual edit). Active rules are
   applied by the agent runtime and every application records a
   ``before/after`` ``quality_score`` delta.
6. Each active rule tracks its own deltas; after ``--demote-after`` uses
   (default 20) a rule that has not improved scores is automatically moved
   to ``status: retired``.

CLI
---
    python -m src.knowledge.promote --min-support 5 --min-confidence 0.8 --dry-run
    python -m src.knowledge.promote --list --audit
    python -m src.knowledge.promote --approve rule-20240612-retry-ids
    python -m src.knowledge.promote --run-promotion
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parents[2]

KNOWLEDGE_DIR = REPO_ROOT / "knowledge"
ENTRIES_FILE = KNOWLEDGE_DIR / "entries.jsonl"
TASKS_FILE = KNOWLEDGE_DIR / "tasks.jsonl"

RULES_DIR =