"""Knowledge-retrieval injection layer.

Before each task is dispatched the task intent is embedded and the KB is
queried for the ``kb.retrieval.top_k`` (k=3) nearest knowledge entries by
cosine similarity over cached task embeddings.  Entries whose cosine
similarity falls below the configured threshold (0.75) are discarded, as are
any entries whose ``status`` is not ``active`` (archived entries are never
deleted, they are simply excluded from retrieval).  Surviving entries are
rendered as a ``## Prior proven plans`` block -- carrying the plan, the tools
used, the noted pitfalls and the plan's measured ``avg_latency`` /
``avg_tokens`` -- and prepended to the task prompt, truncated to fit
``kb.retrieval.max_tokens``.

Every task logs ``kb_hits`` (number of plans injected), ``kb_top_score``
(highest cosine similarity returned) and ``kb_used`` (uids of the injected
plans).

A weekly job re-scores every entry on its actual reuse-to-outcome ratio and
demotes entries with zero hits in the last 30 days to ``archive`` status.

Embeddings are cached in ``knowledge/index.faiss`` and the index is refreshed
incrementally as new JSONL records appear.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

try:  # optional, only used for exact token accounting
    import tiktoken  # type: ignore
except Exception:  # pragma: no cover - tiktoken is optional
    tiktoken = None  # type: ignore

try:
    import faiss  # type: ignore
    import numpy as np
except Exception:  # pragma: no cover - hard dependency at runtime
    faiss = None  # type: ignore
    np = None  # type: ignore

log = logging.getLogger(__name__)

PRIOR_PLANS_HEADING = "## Prior proven plans"

#: Statuses an entry may carry.  Only ``active`` entries are retrievable.
STATUS_ACTIVE = "active"
STATUS_ARCHIVE = "archive"

#: A demotion window of 30 days with zero hits moves an entry to ``archive``.
DEMOTE_AFTER_DAYS = 30


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


@dataclass
class RetrievalConfig:
    """Subset of config governing the knowledge-retrieval injection layer.

    Mirrors the ``kb.retrieval`` section::

        kb:
          retrieval:
            enabled: true
            max_tokens: 400
            top_k: 3
            similarity_threshold: 0.75
            index_path: knowledge/index.faiss
            corpus_path: knowledge/approaches.jsonl
    """

    enabled: bool = True
    max_tokens: int = 400
    top_k: int = 3
    similarity_threshold: float = 0.75
    index_path: Path = Path("knowledge/index.faiss")
    corpus_path: Path = Path("knowledge/approaches.jsonl")
    embedding_dim: int = 384

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "RetrievalConfig":
        raw = raw or {}
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kwargs: dict[str, Any] = {}
        for key, value in raw.items():
            if key not in known:
                continue
            if key in {"index_path", "corpus_path"}:
                kwargs[key] = Path(value)
            else:
                kwargs[key] = value
        return cls(**kwargs)

    def to_mapping(self) -> dict[str, Any]:
        out = asdict(self)
        out["index_path"] = str(self.index_path)
        out["corpus_path"] = str(self.corpus_path)
        return out


# --------------------------------------------------------------------------
# Knowledge entries
# --------------------------------------------------------------------------


@dataclass
class KnowledgeEntry:
    """A single previously-validated plan recovered from the JSONL corpus."""

    approach: str
    tools_used: list[str] = field(default_factory=list)
    pitfalls: list[str] = field(default_factory=list)
    text: str = ""
    uid: str = ""
    offset: int = 0
    #: Measured cost of the plan, surfaced in the injected block.
    avg_latency: float = 0.0
    avg_tokens: int = 0
    #: ``active`` entries are retrievable; ``archive`` entries are not.
    status: str = STATUS_ACTIVE
    #: Reuse counters maintained by the weekly scoring job.
    hits: int = 0
    successes: int = 0
    last_hit_at: float = 0.0
    reuse_to_outcome: float = 0.0

    @classmethod
    def from_record(cls, record: dict[str, Any], offset: int = 0) -> "KnowledgeEntry":
        approach = str(record.get("approach") or record.get("task") or "").strip()
        tools = record.get("tools_used") or record.get("tools") or []
        if isinstance(tools, str):
            tools = [t.strip() for t in tools.split(",") if t.strip()]
        pitfalls = record.get("pitfalls") or record.get("notes") or []
        if isinstance(pitfalls, str):
            pitfalls = [p.strip() for p in pitfalls.split(";") if p.strip()]
        text = approach or str(record.get("text") or "").strip()
        uid = str(
            record.get("id")
            or hashlib.sha1(f"{offset}:{text}".encode("utf-8")).hexdigest()[:16]
       