"""Automatic trace-to-knowledge distillation pipeline.

Every completed task emits a structured trace record to
``.traces/YYYY-MM-DD/<task_id>.json``::

    {
      "schema_version": 1,
      "task_id": "<uuid>",
      "ts": "2024-05-11T02:00:00Z",
      "task_signature": "<normalized prompt hash>:<tool sequence>",
      "tools_used": ["read_file", "edit_file"],
      "latency_ms": 1834,
      "token_cost": 5120,
      "output_hash": "sha256:...",
      "self_score": 0.82
    }

The distiller scans the successful traces (``self_score >= --min-score``),
clusters them by tool-call sequence similarity -- Jaccard overlap on tool
names combined with cosine similarity on a hashed intent embedding -- keeps
every cluster with ``>= --min-occurrences`` successes, and promotes each
surviving cluster to one KB entry::

    {
      "id": "kb-<signature prefix>",
      "title": "<human readable cluster title>",
      "task_class": "<intent class>",
      "trigger_signature": "<normalized intent + tool sequence>",
      "winning_strategy": "<highest scoring strategy summary>",
      "params": {"min_latency_ms": ..., "max_token_cost": ...},
      "verified_at": "2024-05-11T02:00:00Z",
      "source_trace_ids": ["...", "..."],
      "reuse_count": 7
    }

Entries are written one per cluster to ``knowledge/entries/<slug>.md`` with
the schema above as YAML front matter. At most ``--max-entries`` (default 50)
entries are written per run, highest ``reuse_count`` first.

Nightly invocation::

    python -m src.knowledge.trace_distiller --min-occurrences 3

CLI invocation::

    kb distill --since 7d --min-occurrences 3 --max-entries 50 --dry-run
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import math
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

TRACES_DIR = Path(os.environ.get("TRACES_DIR", ".traces"))
KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge"))
ENTRIES_DIR = KNOWLEDGE_DIR / "entries"
INBOX_PATH = KNOWLEDGE_DIR / "inbox.jsonl"
ENTRIES_PATH = KNOWLEDGE_DIR / "entries.jsonl"

SCHEMA_VERSION = 1
_SINCE_RE = re.compile(r"^(\d+)\s*([smhdw])$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

# Clustering thresholds and defaults.
EMBED_DIM = 256
JACCARD_THRESHOLD = 0.6
COSINE_THRESHOLD = 0.75
MIN_OCCURRENCES = 3
MAX_ENTRIES = 50
MIN_SCORE = 0.0


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(ts: _dt.datetime) -> str:
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_prompt(prompt: str) -> str:
    """Normalize a prompt before hashing.

    Lowercases, collapses whitespace, strips trailing punctuation and masks
    opaque identifiers (uuids, hex blobs, paths, numbers) so that semantically
    identical tasks collapse onto one signature.
    """
    text = prompt.strip().lower()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"[\"'`]+", "", text)
    text = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", text)
    text = re.sub(
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        "<uuid>",
        text,
    )
    text = re.sub(r"(?:/[\w.\-]+)+", "<path>", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "<n>", text)
    text = re.sub(r"[.!?,;:]+$", "", text)
    return text


def task_signature(prompt: str, tools: Sequence[str]) -> str:
    """Normalized prompt hash + canonical tool sequence."""
    prompt_hash = hashlib.sha256(normalize_prompt(prompt).encode("utf-8")).hexdigest()[:16]
    tool_seq = ">".join(tools) if tools else "<none>"
    return f"{prompt_hash}:{tool_seq}"


def slugify(text: str, max_len: int = 64) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "untitled"


def parse_since(value: str) -> _dt.timedelta:
    """Parse ``7d``, ``36h``, ``30m``, ``90s``, ``2w`` into a timedelta."""
    match = _SINCE_RE.match(value.strip())
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid --since value {value!r}; expected e.g. 7d, 36h, 30m"
        )
    return _dt.timedelta(seconds=int(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()])


def _read_jsonl(path: Path) -> Iterator[Dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:  # pragma: no cover - defensive
                print(f"[warn] {path}:{lineno}: skipping malformed line ({exc})", file=sys.stderr)


def