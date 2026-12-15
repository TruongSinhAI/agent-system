```python
#!/usr/bin/env python3
"""kb — a tiny knowledge-base CLI.

Storage: knowledge/base.jsonl (one JSON object per line).

Commands
--------
  kb add <text> [--task-type T] [--tag TAG] [--json]
  kb search <query> [--top-k 5] [--min-score 0.7] [--tag TAG]
                    [--filter tag=VALUE] [--json]
  kb stats [--json]
  kb promote <id> [--json]
  kb plan <description> [--task-type T] [--top-k 3] [--min-score 0.6] [--json]

The `plan` command is the task-planner entry point: before a task of a
recurring type is executed it issues a kb search on the task description and
injects the top-k matching records into the prompt as a
`RELEVANT_PRIOR_RUNS` block.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Iterable, Iterator, Optional

# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

KB_DIR = os.environ.get("KB_DIR", os.path.join(os.getcwd(), "knowledge"))
KB_PATH = os.path.join(KB_DIR, "base.jsonl")

# Canonical entries are boosted by this amount when ranking.
CANONICAL_BOOST = 0.1

# Encoder identity. Entries record the encoder they were written with so that
# queries are always embedded with the same encoder used at write time.
ENCODER_NAME = os.environ.get("KB_ENCODER", "hash-tf-idf-v1")
ENCODER_DIM = int(os.environ.get("KB_DIM", "256"))

# Task types that are considered "recurring" and therefore always get a
# prior-run lookup from the planner before execution.
RECURRING_TASK_TYPES = (
    "ingest",
    "summarize",
    "triage",
    "release",
    "backfill",
    "report",
)

# How many prior runs the planner injects into the prompt.
PLANNER_TOP_K = int(os.environ.get("KB_PLANNER_TOP_K", "3"))
PLANNER_MIN_SCORE = float(os.environ.get("KB_PLANNER_MIN_SCORE", "0.6"))

PRIOR_RUNS_HEADER = "RELEVANT_PRIOR_RUNS"


# --------------------------------------------------------------------------
# Encoder
# --------------------------------------------------------------------------

_TOKEN_RE = None


def _tokens(text: str) -> list[str]:
    global _TOKEN_RE
    if _TOKEN_RE is None:
        import re

        _TOKEN_RE = re.compile(r"[a-z0-9]+")
    return _TOKEN_RE.findall(text.lower())


def encode(text: str, dim: int = ENCODER_DIM) -> list[float]:
    """Deterministic, dependency-free encoder.

    A bag-of-words hashed into `dim` buckets, sublinear-scaled and L2
    normalised. Any real encoder (sentence-transformers, openai, ...) can be
    swapped in here; the only contract is that write-time and query-time use
    the same function.
    """
    vec = [0.0] * dim
    for tok in _tokens(text):
        h = int(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).hexdigest(), 16)
        vec[h % dim] += 1.0 + math.log1p(vec[h % dim])
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [v / norm for v in vec]


def cosine(a: Iterable[float], b: Iterable[float]) -> float:
    s = 0.0
    for x, y in zip(a, b):
        s += x * y
    return s


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------


@dataclass
class Entry:
    id: str
    text: str
    task_type: str
    tags: list[str]
    created: float
    canonical: bool
    encoder: str
    vec: list[float]

    @property
    def preview(self) -> str:
        flat = " ".join(self.text.split())
        return flat if len(flat) <= 80 else flat[:77] + "..."

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "task_type": self.task_type,
            "tags": self.tags,
            "created": self.created,
            "canonical": self.canonical,
            "encoder": self.encoder,
            "vec": self.vec,
        }

    @staticmethod
    def from_json(obj: dict) -> "Entry":
        return Entry(
            id=obj["id"],
            text=obj.get("text", ""),
            task_type=obj.get("task_type", ""),
            tags=list(obj.get("tags", [])),
            created=float(obj.get("created", 0.0)),
            canonical=bool(obj.get("canonical", False)),
            encoder=obj.get("encoder", ENCODER_NAME),
            vec=list(obj.get("vec", [])),
        )


def load_entries() -> list[Entry]:
    if not os.path.exists(KB_PATH):
        return []
    out: list[Entry] = []
    with open(KB_PATH, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(Entry.from_json(json.loads(line)))
            except (json.JSONDecodeError, KeyError):
                continue
    return out


def append_entry(entry: Entry) -> None:
    os.makedirs(KB_DIR, exist_ok=True)
    with open(KB_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry.to_json(), ensure_ascii=False) + "\n")


def rewrite_entries(entries: list[Entry]) -> None:
    os.makedirs(KB_DIR, exist_ok=True)
    tmp = KB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e.to_json(), ensure_ascii=False) + "\n")
    os.replace(tmp, KB_PATH)


def find_entry(entries: list[Entry], entry_id: str) -> Optional[Entry]:
    for e in entries:
        if e.id == entry_id or e.id.startswith(entry_id):
            return e
    return None


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


def rank(
    query_vec: list[float],
    entries: list[Entry],
    tag: Optional[str],
    min_score: float,
) -> list[tuple[Entry, float]]:
    scored: list[tuple[Entry, float]] = []
    for e in entries:
        if tag and tag not in e.tags:
            continue
        if not e.vec:
            continue
        score = cosine(query_vec, e.vec)
        if e.canonical:
            score += CANONICAL_BOOST
        if score >= min_score:
            scored.append((e, score))
    scored.sort(key=lambda t: (-t[1], t[0].created))