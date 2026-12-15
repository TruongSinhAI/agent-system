"""Automatic knowledge-capture pipeline.

Appends one JSON object per line to ``knowledge/entries.jsonl`` (append-only,
cheap to inspect and diff). Captures a normalized pattern signature per trace,
deduplicates against existing entries via cosine similarity on the signature
embedding, and reinforces near-duplicates instead of writing them again.

Gated behind the config flag ``kb.auto_capture: true``.

Mining is exposed as a CLI subcommand so the KB grows without manual curation::

    kb extract --since 7d --min-count 3 --dry-run

The same mining pass runs from the daily cron (``kb cron``) immediately after
the performance report, so promoted patterns land in the store on a schedule.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

CONFIG_PATH = Path(os.environ.get("KB_CONFIG", "kb.config.json"))
ENTRIES_PATH = Path(os.environ.get("KB_ENTRIES", "knowledge/entries.jsonl"))
TRACES_PATH = Path(os.environ.get("KB_TRACES", "traces/traces.jsonl"))
PERF_REPORT_CMD = os.environ.get("KB_PERF_REPORT", "kb perf-report")

AUTO_CAPTURE_DEFAULT = False
SIMILARITY_THRESHOLD = 0.85
CONFIDENCE_CEILING = 0.99
CONFIDENCE_NUDGE = 0.02
EMBEDDING_DIM = 256
STALE_DAYS_DEFAULT = 90

# Mining defaults.
EWMA_ALPHA = 0.3
MAX_SOURCE_TRACE_IDS = 20
DEFAULT_SINCE = "7d"
DEFAULT_MIN_COUNT = 3
UNCHANGED_EPSILON_MS = 0.5


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load config; missing file yields an empty config (flag defaults off)."""
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def auto_capture_enabled(config: Mapping[str, Any] | None = None) -> bool:
    cfg = config if config is not None else load_config()
    kb = cfg.get("kb")
    if isinstance(kb, Mapping):
        return bool(kb.get("auto_capture", AUTO_CAPTURE_DEFAULT))
    return bool(cfg.get("kb.auto_capture", AUTO_CAPTURE_DEFAULT))


# --------------------------------------------------------------------------- #
# Entry
# --------------------------------------------------------------------------- #


@dataclass
class Entry:
    signature: str
    embedding: list[float]
    task_type: str
    input_schema_hash: str
    payload: dict[str, Any] = field(default_factory=dict)
    hit_count: int = 1
    confidence: float = 0.5
    created_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    success_count: int = 0
    avg_latency_ms: float = 0.0
    tool_chain: list[str] = field(default_factory=list)
    param_ranges: dict[str, list[float]] = field(default_factory=dict)
    source_trace_ids: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, line: str) -> "Entry":
        raw = json.loads(line)
        known = {f for f in cls.__dataclass_fields__}
        return cls(
            **{k: v for k, v in raw.items() if k in known},
            payload=raw.get("payload", {}),
        )


# --------------------------------------------------------------------------- #
# Signature + embedding
# --------------------------------------------------------------------------- #


def _stable_hash(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def normalize_schema(schema: Any) -> str:
    """Canonicalize an input schema so equivalent schemas hash identically."""
    if isinstance(schema, Mapping):
        items = sorted((str(k), normalize_schema(v)) for k, v in schema.items())
        return json.dumps(dict(items), sort_keys=True)
    if isinstance(schema, (list, tuple)):
        return json.dumps([normalize_schema(v) for v in schema], sort_keys=True)
    return json.dumps(schema, sort_keys=True, default=str)


def pattern_signature(task_type: str, input_schema: Any) -> tuple[str, str]:
    """Return (signature, input_schema_hash) from task_type + schema hash."""
    schema_hash = _stable_hash(normalize_schema(input_schema))
    signature = f"{(task_type or 'unknown').strip().lower()}::{schema_hash}"
    return signature, schema_hash


def embed(signature: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Deterministic hashing embedding; stable across runs and processes."""
    vec = [0.0] * dim
    counter = 0
    while counter < len(signature):
        digest = hashlib.blake2b(
            signature[counter : counter +