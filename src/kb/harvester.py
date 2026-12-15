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

Cron
----
  15 2 * * *  /usr/bin/env python3 -m knowledge_harvester --nightly >> \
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
TRACES_DIR = Path(os.environ.get("KB_TRACES_DIR", "/var/lib/kb/traces"))
KB_PATH = Path(os.environ.get("KB_PATH", "/var/lib/kb/kb.jsonl"))
STATE_PATH = Path(os.environ.get("KB_HARVESTER_STATE", "/var/lib/kb/harvester.state.json"))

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


def merge_vectors(vs: Iterable[Dict[str, int]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for v in vs:
        for k, w in v.items():
            out[k] = out.get(k, 0) + w
    return out


def signature_hash(signature: str) -> str:
    return hashlib.sha1(normalize_text(signature).encode("utf-8")).hexdigest()[:16]


def params_hash(params: dict) -> str:
    blob = json.dumps(params or {}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# trace record
# --------------------------------------------------------------------------


@dataclass
class Trace:
    task_id: str
    task_text: str
    tool_sequence: List[dict]
    params: dict
    duration_ms: int
    retry_count: int
    ts: str
    ok: bool = True

    @classmethod
    def from_raw(cls, raw: dict) -> "Trace":
        return cls(
            task_id=str(raw.get("task_id") or raw.get("id") or ""),
            task_text=str(raw.get("task") or raw.get("text") or ""),
            tool_sequence=list(raw.get("tools") or raw.get("tool_sequence") or []),
            params=dict(raw.get("params") or {}),
            duration_ms=int(raw.get("duration_ms") or 0),
            retry_count=int(raw.get("retry_count") or 0),
            ts=str(raw.get("ts") or ""),
            ok=bool(raw.get("ok", True)),
        )

    def signature(self) -> str:
        return normalize_text(self.task_text)

    def extract(self) -> Tuple[str, List[dict], str, int, int]:
        """(task_signature, tool_sequence, params_hash, duration_ms, retry_count)"""
        return (
            self.signature(),
            self.tool_sequence,
            params_hash(self.params),
            self.duration_ms,
            self.retry_count,
        )


# --------------------------------------------------------------------------
# clustering
# --------------------------------------------------------------------------


@dataclass
class Cluster:
    members: List[Trace] = field(default_factory=list)
    vectors: List[Dict[str, int]] = field(default_factory=list)
    centroid: Dict[str, int] = field(default_factory=dict)

    def add(self, trace: Trace, vec: Dict[str, int]) -> None:
        self.members.append(trace)
        self.vectors.append(vec)
        self.centroid = merge_vectors(self.vectors)

    @property
    def size(self) -> int:
        return len(self.members)


def cluster_traces(traces: Sequence[Trace],
                   threshold: float = COSINE_THRESHOLD) -> List[Cluster]:
    """Greedy centroid clustering; a trace joins the best cluster >= threshold."""
    clusters: List[Cluster] = []
    for t in traces:
        vec = vectorize(shingles(t.task_text))
        if not vec:
            continue
        best, best_sim = None, 0.0
        for c in clusters:
            sim = cosine(vec, c.centroid)
            if sim > best_sim:
                best, best_sim = c, sim
        if best is not None and best_sim >= threshold:
            best.add(t, vec)
        else:
            c = Cluster()
            c.add(t, vec)
            clusters.append(c)
    return clusters


# --------------------------------------------------------------------------
# KB entry construction
# --------------------------------------------------------------------------


