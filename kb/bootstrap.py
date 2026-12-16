#!/usr/bin/env python3
"""
bootstrap_knowledge_base.py — one-time seeding of an empty knowledge base.

Seeds a fresh instance from artifacts that already exist in the repo so that
onboarding never lands on an empty KB:

  1. task patterns  — last N days of task logs, normalized into canonical
                      `task_type` patterns (frequency-ranked, deduplicated).
  2. reference      — README.md, docs/**, and config files, chunked by heading.
  3. pitfalls       — 10-20 'known pitfall' entries derived from git commit
                      messages matching fix/patch/hotfix.
  4. task traces    — last 7 days of *successful* task traces mined into
                      structured entries at kb/entries.jsonl, seeded with the
                      top 20 most frequent task signatures.

Every entry carries source attribution and a deterministic retrieval
embedding key. Idempotent: refuses to run against a non-empty KB unless
--force. Wired into onboarding via `bootstrap_if_empty()`.

Usage:
    python scripts/bootstrap_knowledge_base.py
    python scripts/bootstrap_knowledge_base.py --days 30 --force --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KB_PATH = REPO_ROOT / ".kb" / "knowledge_base.json"
STAMP_PATH = REPO_ROOT / ".kb" / "bootstrap.stamp"
LOG_DIRS = ("logs", "var/logs", ".logs")
LOG_GLOBS = ("*.log", "*.jsonl", "*.ndjson")

REFERENCE_GLOBS = (
    "README.md",
    "README.rst",
    "docs/**/*.md",
    "docs/**/*.rst",
    "docs/**/*.txt",
)
CONFIG_GLOBS = (
    "*.yml",
    "*.yaml",
    "*.toml",
    "*.ini",
    "*.cfg",
    ".env.example",
    "config/**/*",
)

LOOKBACK_DAYS = 30
MIN_PITFALLS = 10
MAX_PITFALLS = 20
MIN_PATTERN_COUNT = 2
MAX_PATTERNS = 40
MAX_CHUNK_CHARS = 1200
MAX_ENTRIES_PER_FILE = 12

PITFALL_RE = re.compile(r"\b(fix(es|ed)?|patch|hotfix)\b", re.IGNORECASE)
NOISE_TOKENS = re.compile(
    r"(?:[0-9a-f]{7,40}|\b\d{3,}\b|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

# --------------------------------------------------------------------------
# Task-trace mining configuration
# --------------------------------------------------------------------------

TRACE_LOOKBACK_DAYS = 7
TRACE_KB_PATH = REPO_ROOT / "kb" / "entries.jsonl"
TRACE_DIRS = ("traces", "var/traces", ".traces", "logs/traces")
TRACE_GLOBS = ("*.jsonl", "*.ndjson", "*.json")
TRACE_SUCCESS_OUTCOMES = frozenset({"success", "ok", "succeeded", "pass", "done"})
TOP_SIGNATURES = 20

SCHEMA_VERSION = 1


# --------------------------------------------------------------------------
# Entry model
# --------------------------------------------------------------------------


@dataclass
class Entry:
    kind: str  # task_pattern | reference | pitfall | task_trace
    title: str
    body: str
    source: str  # human-readable attribution
    source_ref: str  # machine-resolvable pointer (path, sha, log range)
    embedding_key: str
    tags: list[str] = field(default_factory=list)
    weight: int = 1
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict:
        return asdict(self)


def slug(text: str, limit: int = 60) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text[:limit].strip("-") or "entry"


def embedding_key(kind: str, title: str, source_ref: str) -> str:
    """Deterministic retrieval key: kind + normalized title + source digest."""
    norm = re.sub(r"\s+", " ", title.lower()).strip()
    digest = hashlib.sha1(f"{kind}|{source_ref}".encode()).hexdigest()[:10]
    return f"kb:{kind}:{slug(norm, 40)}:{digest}"


def make_entry(kind, title, body, source, source_ref, tags=(), weight=1) -> Entry:
    return Entry(
        kind=kind,
        title=title.strip(),
        body=body.strip(),
        source=source,
        source_ref=source_ref,
        embedding_key=embedding_key(kind, title, source_ref),
        tags=list(tags),
        weight=weight,
    )


# --------------------------------------------------------------------------
# 1. Task logs -> canonical task_type patterns
# --------------------------------------------------------------------------


def iter_log_files(root: Path) -> Iterator[Path]:
    for d in LOG_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for pattern in LOG_GLOBS:
            yield from sorted(base.rglob(pattern))


def extract_task_type(line: str) -> str | None:
    """Pull a task_type value out of a log line (JSON or key=value form)."""
    m = re.search(r'"task_type"\s*:\s*"([^"]+)"', line)
    if m:
        return m.group(1)
    m = re.search(r"task_type[=:\s]+([A-Za-z0-9_.\-/]+)", line)
    if m:
        return m.group(1)
    return None


def canonicalize(raw: str) -> str:
    """Collapse an instance into a canonical pattern."""
    t = raw.strip().lower()
    t = NOISE_TOKENS.sub("<n>", t)
    t = re.sub(r"[^a-z0-9_.\-/<:]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def harvest_task_patterns(root: Path, days: int) -> tuple[list[Entry], Counter]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    counts: Counter[str] = Counter()
    files_seen = 0

    for path in iter_log_files(root):
        files_seen += 1
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    raw = extract_task_type(line)
                    if not raw:
                        continue
                    counts[canonicalize(raw)] += 1
        except OSError:
            continue

    entries = [
        make_entry(
            kind="task_pattern",
            title=f"task pattern: {pat}",
            body=f"Observed {n}x in the last {days} days of task logs.",
            source=f"task logs ({files_seen} files)",
            source_ref=f"logs:{pat}",
            tags=("task", "pattern"),
            weight=min(n, 10),
        )
        for pat, n in counts.most_common(MAX_PATTERNS)
        if n >= MIN_PATTERN_COUNT
    ]
    return entries, counts


# --------------------------------------------------------------------------
# 2. Reference docs -> heading-chunked entries
# --------------------------------------------------------------------------


def iter_reference_files(root: Path) -> Iterator[Path]:
    seen: set[Path] = set()
    for pattern in REFERENCE_GLOBS + CONFIG