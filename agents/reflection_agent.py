```python
"""Nightly ReflectionAgent.

Reads the day's KB entries, groups them by ``task_type``, distils each group
into at most three candidate lessons of the form::

    for <task_type>, the <tool_sequence> pattern succeeded N times with
    median <duration>ms

Candidate lessons are deduplicated against existing KB entries by semantic
similarity (cosine > 0.92 merges into the existing entry instead of being
appended) and are written to a ``kb_proposals.jsonl`` queue. A human promotes
them with::

    kb add --from-proposal <id>

Scheduling is delegated to the existing cron runner::

    cron add reflection_agent.nightly --max-proposals 3
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

KB_PATH = Path(os.environ.get("KB_PATH", "kb.jsonl"))
PROPOSAL_QUEUE = Path(os.environ.get("KB_PROPOSALS", "kb_proposals.jsonl"))
EMBED_DIM = int(os.environ.get("KB_EMBED_DIM", 512))
MERGE_COSINE = float(os.environ.get("KB_MERGE_COSINE", "0.92"))
MAX_PROPOSALS = int(os.environ.get("KB_MAX_PROPOSALS", "3"))

TOOL_SEP = " -> "


# --------------------------------------------------------------------------
# embeddings
# --------------------------------------------------------------------------
def _tokenize(text: str) -> List[str]:
    out: List[str] = []
    for raw in text.lower().replace("->", " ").replace(",", " ").split():
        tok = raw.strip(".;:!?'\"")
        if tok:
            out.append(tok)
    return out


def embed(text: str, dim: int = EMBED_DIM) -> List[float]:
    """Deterministic bag-of-trigrams embedding.

    Swap in a real encoder by setting ``KB_EMBEDDER`` to a callable; the
    agent only requires ``embed(text) -> Sequence[float]``.
    """
    override = os.environ.get("KB_EMBEDDER")
    if override:
        import importlib

        mod_name, _, attr = override.partition(":")
        mod = importlib.import_module(mod_name)
        return list(getattr(mod, attr or "embed")(text, dim))

    tokens = _tokenize(text)
    feats: List[str] = list(tokens)
    feats += [f"{a}|{b}" for a, b in zip(tokens, tokens[1:])]
    feats += [f"{a}|{b}|{c}" for a, b, c in zip(tokens, tokens[1:], tokens[2:])]
    vec = [0.0] * dim
    for feat in feats:
        h = int.from_bytes(hashlib.blake2b(feat.encode(), digest_size=8).digest(), "big")
        vec[h % dim] += 1.0 if (h >> 63) & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    n = min(len(a), len(b))
    dot = sum(x * y for x, y in zip(a[:n], b[:n]))
    na = math.sqrt(sum(x * x for x in a[:n])) or 1.0
    nb = math.sqrt(sum(y * y for y in b[:n])) or 1.0
    return dot / (na * nb)


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------
@dataclass
class KBEntry:
    id: str
    text: str
    task_type: str = ""
    tool_sequence: str = ""
    created_at: str = ""
    meta: Dict[str, object] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict) -> "KBEntry":
        return cls(
            id=str(raw.get("id") or uuid.uuid4()),
            text=str(raw.get("text", "")),
            task_type=str(raw.get("task_type", "")),
            tool_sequence=str(raw.get("tool_sequence", "")),
            created_at=str(raw.get("created_at", "")),
            meta=dict(raw.get("meta") or {}),
        )

    def to_dict(self) -> dict:
        d = {
            "id": self.id,
            "text": self.text,
            "task_type": self.task_type,
            "tool_sequence": self.tool_sequence,
            "created_at": self.created_at,
        }
        if self.meta:
            d["meta"] = self.meta
        return d


@dataclass
class Proposal:
    id: str
    text: str
    task_type: str
    tool_sequence: str
    n: int
    median_ms: float
    action: str  # "append" | "merge"
    merge_into: Optional[str]
    similarity: float
    created_at: str
    status: str = "pending"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "task_type": self.task_type,
            "tool_sequence": self.tool_sequence,
            "n": self.n,
            "median_ms": self.median_ms,
            "action": self.action,
            "merge_into": self.merge_into,
            "similarity": round(self.similarity, 4),
            "created_at": self.created_at,
            "status": self.status,
        }


# --------------------------------------------------------------------------
# stores
# --------------------------------------------------------------------------
def _read_jsonl(path: Path) -> List[dict]:
    if not path.exists():
        return []
    rows: List[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rows


def _append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def load_kb(path: Path = KB_PATH) -> List[KBEntry]:
    return [KBEntry.parse(r) for r in _read_jsonl(path)]


def load_proposals(path: Path = PROPOSAL_QUEUE) -> List[dict]:
    return _read_jsonl(path)


def day_entries(entries: Iterable[KBEntry], on: date) -> List[KBEntry]:
    out = []
    for e in entries:
        stamp = e.created_at[:10]
        if not stamp:
            continue
        try:
            if date.fromisoformat(stamp) == on:
                out.append(e)
        except ValueError:
            continue
    return out


# --------------------------------------------------------------------------
# distillation
# --------------------------------------------------------------------------
def _pattern_of(e: KBEntry) -> str:
    if e.tool_sequence:
        return e.tool_sequence
    seq = e.meta.get("tool_sequence") or e.meta.get("tools") or ""
    if isinstance(seq, (list, tuple)):
        seq = TOOL_SEP.join(str(t) for t in seq)
    return str(seq)


def distil(groups: Dict[str, List[KBEntry]], max_proposals: int) -> List[Proposal]:
    """One proposal per task_type group, richest patterns first."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    proposals: List[Proposal] = []
   