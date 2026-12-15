```python
#!/usr/bin/env python3
"""Knowledge-base bootstrap pipeline.

Runs nightly and auto-populates an empty KB from three sources:

  1. task traces   -- last 30 days of task traces, rendered as
                      task type -> prompt used -> duration -> token count
  2. config/docs   -- operator config files and README docs, chunked at
                      800 tokens with 100-token overlap
  3. seed          -- hand-authored ``kb/seed/domain_defaults.yaml``

Every entry is appended to ``kb/entries.jsonl`` as JSONL with the schema::

    {id, kind, source, text, embedding_ref, created_at, hit_count, last_hit_at}

A ``kb stats`` CLI subcommand prints the entry count, the kind
distribution, and the top-10 most-hit entries.

Usage::

    python kb_bootstrap.py bootstrap [--days 30] [--dry-run]
    python kb_bootstrap.py stats
    python kb_bootstrap.py stats --top 20
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KB_DIR = Path(os.environ.get("KB_DIR", "kb"))
ENTRIES_PATH = KB_DIR / "entries.jsonl"
SEED_PATH = KB_DIR / "seed" / "domain_defaults.yaml"
TRACES_DIR = Path(os.environ.get("KB_TRACES_DIR", "traces"))
CONFIG_GLOBS = ("*.yaml", "*.yml", "*.toml", "*.ini", "*.conf", "*.json")
DOC_GLOBS = ("README*", "README.*", "*.md", "*.rst")
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "build", "dist"}

TRACE_WINDOW_DAYS = 30
CHUNK_TOKENS = 800
CHUNK_OVERLAP = 100
EMBEDDING_MODEL = "text-embedding-v1"

KIND_TRACE = "task_trace"
KIND_CONFIG = "operator_config"
KIND_DOC = "doc"
KIND_SEED = "seed"

SCHEMA_FIELDS = (
    "id",
    "kind",
    "source",
    "text",
    "embedding_ref",
    "created_at",
    "hit_count",
    "last_hit_at",
)


# --------------------------------------------------------------------------
# Entry model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class KBEntry:
    id: str
    kind: str
    source: str
    text: str
    embedding_ref: str
    created_at: str
    hit_count: int = 0
    last_hit_at: str | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "kind": self.kind,
                "source": self.source,
                "text": self.text,
                "embedding_ref": self.embedding_ref,
                "created_at": self.created_at,
                "hit_count": self.hit_count,
                "last_hit_at": self.last_hit_at,
            },
            ensure_ascii=False,
            sort_keys=False,
        )

    @classmethod
    def from_json(cls, raw: str) -> "KBEntry":
        obj = json.loads(raw)
        return cls(
            id=obj["id"],
            kind=obj["kind"],
            source=obj["source"],
            text=obj["text"],
            embedding_ref=obj["embedding_ref"],
            created_at=obj["created_at"],
            hit_count=int(obj.get("hit_count", 0)),
            last_hit_at=obj.get("last_hit_at"),
        )


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def make_entry(kind: str, source: str, text: str) -> KBEntry:
    """Build an entry with a deterministic id derived from source + text."""
    digest = hashlib.sha1(f"{kind}\x00{source}\x00{text}".encode("utf-8")).hexdigest()
    return KBEntry(
        id=f"kb-{digest[:16]}",
        kind=kind,
        source=source,
        text=text,
        embedding_ref=f"{EMBEDDING_MODEL}:{digest}",
        created_at=_now(),
    )


# --------------------------------------------------------------------------
# Tokenisation / chunking (approximate: 4 chars per token)
# --------------------------------------------------------------------------


def approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def chunk_text(text: str, size: int = CHUNK_TOKENS, overlap: int = CHUNK_OVERLAP) -> Iterator[str]:
    """Split *text* into ~*size*-token windows with *overlap* token overlap."""
    if overlap >= size:
        raise ValueError("overlap must be smaller than chunk size")
    chars_per_token = 4
    step = max(1, (size - overlap) * chars_per_token)
    window = size * chars_per_token
    if len(text) <= window:
        if text.strip():
            yield text
        return
    start = 0
    while start < len(text):
        yield text[start : start + window]
        if start + window >= len(text):
            break
        start += step


# --------------------------------------------------------------------------
# Source 1: task traces (last N days)
# --------------------------------------------------------------------------


def iter_recent_traces(days: int = TRACE_WINDOW_DAYS, root: Path = TRACES_DIR) -> Iterator[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    if not root.exists():
        return
    for path in sorted(root.rglob("*.json")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        try:
            with path.open("r", encoding="utf-8") as fh:
                trace = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        ts = trace.get("started_at") or trace.get("timestamp")
        if not ts:
            continue
        try:
            when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when < cutoff:
            continue
        yield trace


def trace_to_text(trace: dict) -> str:
    """Render task type -> prompt used -> duration -> token count."""
    task_type = trace.get("task_type") or trace.get("type") or "unknown"
    prompt = (trace.get("prompt") or trace.get("prompt_used") or "").strip()
    duration = trace.get("duration_s") or trace.get("duration") or 0
    tokens = trace.get("tokens") or trace.get("token_count") or 0
    return (
        f"task_type: {task_type}\n"
        f"prompt: {prompt}\n"
        f"duration_s: {duration}\n"
        f"tokens: {tokens}\n"
    )


def bootstrap_traces(days: int = TRACE_WINDOW_DAYS) -> Iterator[KBEntry]:
    for trace in iter_recent_traces(days):
        source = trace.get("trace_id") or trace.get("id") or "trace:unknown"
        yield make_entry(KIND_TRACE, f"traces/{source}", trace_to_text(trace))


# --------------------------------------------------------------------------
# Source 2: operator config files and README docs
# --------------------------------------------------------------------------


def _walk(root: Path, patterns: Sequence[str]) -> Iterator[Path]:
    if not root.exists():
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if any(path.match(pat) or pat in path.name for pat in patterns):
            yield path


def bootstrap_configs(root: Path = Path(".")) -> Iterator[KBEntry]:
    for path in _walk(root, CONFIG_GLOBS):
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = path.as_posix()
        for i, chunk in enumerate(chunk_text(body)):
            yield make_entry(KIND_CONFIG, f"{rel}#chunk{i}", chunk)


def bootstrap_docs(root: