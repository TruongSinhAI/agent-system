```python
#!/usr/bin/env python3
"""
Success Pattern Distiller
=========================

Nightly cron job that mines daily *successful* task traces for reusable
knowledge and distils it into a versioned knowledge base.

Pipeline
--------
1. PULL      all task traces where status = 'success'
2. CLUSTER   by task-type signature (tool-call sequence + input schema hash),
             using n-gram (shingle) similarity with a threshold of 0.75
3. EXTRACT   for clusters with >= 3 occurrences:
               * the common ("winning") tool-call sequence
               * the parameters that most often preceded completion
               * retry-then-succeed branches
4. EMIT      a knowledge entry:
               {id, task_signature, winning_sequence: [step, ...],
                failure_modes_avoided: [], sample_trace_ids: [],
                confidence: occurrence_count / cluster_size,
                created_at, source: 'auto_distilled'}
5. WRITE     knowledge_base/entries.jsonl and index it by task_signature
             (knowledge_base/index.json)

Usage
-----
    # human review only, nothing is written
    python success_pattern_distiller.py --dry-run

    # nightly cron: distil + commit
    python success_pattern_distiller.py --commit

    # install the nightly crontab entry
    python success_pattern_distiller.py --install-cron

Exit codes: 0 = ok, 1 = fatal error, 2 = dry-run candidates found.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sqlite3
import sys
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

LOG = logging.getLogger("success_pattern_distiller")

# --------------------------------------------------------------------------- #
# Configuration defaults
# --------------------------------------------------------------------------- #

DEFAULT_DB = os.environ.get("SPD_DB", "traces.db")
DEFAULT_KB_DIR = os.environ.get("SPD_KB_DIR", "knowledge_base")
DEFAULT_THRESHOLD = 0.75