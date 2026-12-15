```python
"""
knowledge_harvester.py

Nightly automatic knowledge harvester.

Mines the previous day's successful task traces (681/day expected) and emits
KB entries of kind 'playbook' for every recurring task signature.

Pipeline
--------
  1. load yesterday's successful traces
  2. per trace extract (task_signature, tool_sequence, params_hash,
     duration_ms, retry_count)
  3. normalize signature: lowercase -> strip IDs / paths / numbers -> 3-gram
     shingles -> tf-idf-free binary vector
  4. cluster traces by cosine similarity >= 0.85 (greedy centroid merge)
  5. clusters with >= 3 occurrences emit a KB entry
  6. dedup by signature hash: increment success_count instead of duplicating
  7. wired into the main loop as `harvester.run(traces=yesterday)` right after
     the daily rollup

Auto-harvest pipeline (end of day)
----------------------------------
  Runs at `0 2 * * *` over the day's successful task traces. For each task it
  extracts:

    - task_type
    - input signature
    - tool/step sequence
    - final output shape
    - duration (ms)
    - token cost

  Traces are clustered by (task_type, input embedding) with cosine >= 0.85 and
  each cluster emits a KB entry of schema:

    {
      "id": str,
      "kind": "playbook",
      "trigger": str,
      "steps": [str, ...],
      "expected_output_shape": str,
      "avg_latency_ms": float,
      "avg_tokens": float,
      "confidence": float,
      "source_task_ids": [str, ...]
    }

  Entries are deduplicated against existing entries by trigger similarity
  (cosine >= TRIGGER_DEDUP_THRESHOLD); a match bumps `confidence` and
  `use_count` instead of creating a duplicate.

  CLI:  python -m src.kb.harvester --date today --dry-run

CLI
---
  system kb harvest [--dry-run] [--since 7d]

  reads the execution trace log, clusters successful runs by task_signature,
  and writes/updates knowledge entries.

  promotion rules
    - a signature is promoted to a durable KB entry after 3 successful runs
      (MIN_CLUSTER_SIZE)
    - a signature whose runs vary by more than 2x in duration is never
      promoted (ambiguous winner)
    - an entry with 0 successes in the last 30 days decays to 'stale'

Cron
----
  15 2 * * *  /usr/bin/env python3 -m knowledge_harvester --nightly >> \
              /var/log/kb/harvester.log 2>&1
  20 2 * * *  /usr/bin/env python3 -m knowledge_harvester kb harvest \
              --since 7d >> /var/log/kb/harvester.log 2>&1
  0 2 * * *   /usr/bin/env python3 -m src.kb.harvester --date today >> \
              /var/log/kb/harvester.log 2>&1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

COSINE_THRESHOLD = 0.85      # min similarity to join a cluster
MIN_CLUSTER_SIZE = 3         # occurrences required to emit a KB entry
SHINGLE_N = 3                # n-gram size for signature shingles
DURATION_VARIANCE_MAX = 2.0  # max (max/min) duration spread for promotion
STALE_AFTER_DAYS = 30        # 0 successes in this window decays an entry
TRACES_DIR = Path(os.environ.get("KB_TRACES_DIR", "/var/lib/kb/traces"))
KB_PATH = Path(os.environ.get("KB_PATH", "/var/lib/kb/kb.jsonl"))
STATE_PATH = Path(os.environ.get("KB_HARVESTER_STATE", "/var/lib/kb/harvester.state.json"))

STATUS_DURABLE = "durable"
STATUS_STALE = "stale"

# auto-harvest pipeline
TRIGGER_DEDUP_THRESHOLD = 0.90   # trigger similarity that counts as a duplicate
CONFIDENCE_FLOOR = 0.05          # min bump applied to a matched entry
CONFIDENCE_CEILING = 0.99        # cap on confidence
PLAYBOOK_KIND = "playbook"

# --------------------------------------------------------------------------
# signature normalization
# --------------------------------------------------------------------------

# order matters: paths first, then ids, then numbers
_RE_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/)[^\s'\"]*[A-Za-z0-9_./\\-]")
_RE_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4]-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_RE_HEXID = re.compile(r"\b(?:0x)?[0-9a-f]{8,}\b")
_RE_NUM = re.compile(r"\b\d+(?:\.\d+)?\b")
_RE_WS = re.compile(r"\s+")
_RE_PUNCT = re.compile(r"[^\w\s]")


def normalize_text(text: str) -> str:
    """lowercase -> unicode fold -> strip paths/ids/numbers -> collapse ws."""
    t = unicodedata.normalize("NFKC", text or "").lower()
    t = _RE_PATH.sub(" ", t)
    t = _RE_UUID.sub(" ", t)
    t = _RE_HEXID.sub(" ", t)
    t = _RE_NUM.sub(" ", t)
    t = _RE_PUNCT.sub(" ", t)
    return _RE_WS.sub(" ", t).strip()


def shingles(text: str, n: int = SHINGLE_N) -> List[str]:
    """3-gram shingles over the normalized token stream."""
    toks = normalize_text(text).split()
    if not toks:
        return []
    if len(toks) < n:
        return [" ".join(toks)]
    return [" ".join(toks[i:i + n]) for i in range(len(toks) - n + 1)]


def vectorize(sh: Sequence[str]) -> Dict[str, int]:
    v: Dict[str, int] = {}
    for s in sh:
        v[s] = v.get(s, 0) + 1
    return v


def cosine(a: Dict[str, int], b: Dict[str, int]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(w * b.get(k, 0) for k, w in a.items())
    if dot == 0:
        return 0.0
    na = sum(w * w for w in a.values()) ** 0.5
    nb = sum(w * w for w in b.values()) ** 0.5
    return dot / (na * nb)


def merge_vectors(vs: Iterable[Dict[str, int]]) -> Dict[str, float]:
    """Sum weighted vectors into a single centroid."""
    out: Dict[str, float] = {}
    for v in vs:
        for k, w in v.items():
            out[k] = out.get(k, 0.0) + float(w)
    return out


def centroid_vector(vs: Iterable[Dict[str, int