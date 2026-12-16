```python
#!/usr/bin/env python3
"""Nightly knowledge consolidation job.

Usage:
    python consolidate.py --nightly [--dry-run]
    python consolidate.py --weekly

Behaviour:
  1. Load knowledge entries (JSON) from `knowledge/entries.json`.
  2. Cluster entries by task_signature similarity (Jaccard > 0.6).
  3. Merge each cluster into a single generalized entry:
       - hit_count  = sum of member hit_counts
       - confidence = mean of member confidences
       - task_signature = union of member signatures
       - rule text = most frequent / most general member rule
       - proven_count = merged hit_count (evidence behind the rule)
  4. Promote every cluster with hits >= 3 into a durable playbook under
     `knowledge/playbooks/<slug>.md`, carrying a one-line rule and a
     proven-count.
  5. Archive entries untouched for 30 days into `knowledge/archive.json`
     unless hit_count >= 3.
  6. Write `knowledge/curated.md` — human-readable digest of the top 20
     highest-confidence generalized rules.
  7. Append merge/promote/archive counts to `logs/consolidation.log`.
  8. `--weekly` prints a digest: top 5 playbooks by hits, top 3 most
     expensive task signatures, and any cluster whose success rate is
     degrading.

`--dry-run` reports every action that would be taken and writes nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Sequence, Set, Tuple

KNOWLEDGE_DIR = "knowledge"
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.json")
CURATED_PATH = os.path.join(KNOWLEDGE_DIR, "curated.md")
PLAYBOOK_DIR = os.path.join(KNOWLEDGE_DIR, "playbooks")
ARCHIVE_PATH = os.path.join(KNOWLEDGE_DIR, "archive.json")
LOG_PATH = os.path.join("logs", "consolidation.log")

JACCARD_THRESHOLD = 0.6
STALE_DAYS = 30
STALE_MIN_HITS = 3
