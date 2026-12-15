"""Nightly knowledge-base ingestion pipeline.

Reads completed task traces from the previous run window, normalizes each
trace into an intent signature, clusters the signatures by embedding
similarity (threshold 0.85), and promotes clusters that are both large
(>= 5 members) and perfectly successful (100%) into reusable KB entries of
type ``procedure``.

Guarantees
----------
* 444 daily traces never produce 444 entries: dedup happens twice, once
  inside the nightly batch (identical/near-identical candidate templates are
  collapsed) and once against the existing KB corpus (an existing entry is
  updated -- hit_count / last_validated / source_task_ids -- instead of
  being duplicated).
* Writes are atomic and idempotent: re-running the job for the same date is
  a no-op.

Usage
-----
    python -m pipeline.kb_ingest --date 2024-05-01
    python -m pipeline.kb_ingest --traces traces/2024-05-01.jsonl --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

CLUSTER_SIMILARITY_THRESHOLD = 0.85   # cosine similarity required to join a cluster
DEDUP_SIMILARITY_THRESHOLD = 0.85     # cosine similarity treated as "same procedure"
MIN_CLUSTER_MEMBERS = 5               # minimum successful members to promote
MIN_SUCCESS_RATE = 1.0                # 100% success required for auto-promotion
MIN_SEQUENCE_CONSISTENCY = 0.80       # share of members sharing the winning sequence

EMBEDDING_DIM = 512
TRACE_DIR = Path("traces")
KB_DIR = Path("knowledge/procedures")
KB_STATE_FILE = Path("knowledge/.kb_ingest_state.json")

OUTCOME_SUCCESS = "