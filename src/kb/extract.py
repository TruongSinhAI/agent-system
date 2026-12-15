"""Automatic knowledge-capture pipeline.

Appends one JSON object per line to ``knowledge/entries.jsonl`` (append-only,
cheap to inspect and diff). Captures a normalized pattern signature per trace,
deduplicates against existing entries via cosine similarity on the signature
embedding, and reinforces near-duplicates instead of writing them again.

Gated behind the config flag ``kb.auto_capture: true``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

CONFIG_PATH = Path(os.environ.get("KB_CONFIG", "kb.config.json"))
ENTRIES_PATH = Path(os.environ.get("KB_ENTRIES", "knowledge/entries.jsonl"))

AUTO_CAPTURE_DEFAULT = False
SIMILARITY_THRESHOLD = 0.85
CONFIDENCE_CEILING = 0.99
CONFIDENCE_NUDGE = 0.02
EMBEDDING_DIM = 256
STALE_DAYS_DEFAULT = 90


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
            signature[counter : counter + 64].encode("utf-8"),
            digest_size=8,
        ).digest()
        for i in range(0, len(digest), 2):
            idx = int.from_bytes(digest[i : i + 2], "big") % dim
            vec[idx] += 1.0 if digest[i] & 1 else -1.0
        counter += 64
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    dot = sum(a[i] * b[i] for i in range(n))
    na = math.sqrt(sum(a[i] * a[i] for i in range(n)))
    na_b = math.sqrt(sum(b[i] * b[i] for i in range(n)))
    if na == 0.0 or na_b == 0.0:
        return 0.0
    return dot / (na * na_b)


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #


def iter_entries(path: Path = ENTRIES_PATH) -> Iterator[Entry]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield Entry.from_json(line)
            except (json.JSONDecodeError, TypeError, ValueError):
                print(f"warn: skipping corrupt line {lineno} in {path}", file=sys.stderr)


def append_entry(entry: Entry, path: Path = ENTRIES_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(entry.to_json() + "\n")


def rewrite_entries(entries: Iterable[Entry], path: Path = ENTRIES_PATH) -> None:
    """Compaction helper for dedupe/prune; not used on the capture hot path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(entry.to_json() + "\n")
    tmp.replace(path)


def find_near_duplicate(
    embedding: Sequence[float],
    threshold: float = SIMILARITY_THRESHOLD,
    path: Path = ENTRIES_PATH,
) -> tuple[Entry | None, float]:
    best: Entry | None = None
    best_sim = -1.0
    for entry in iter_entries(path):
        sim = cosine(embedding, entry.embedding)
        if sim > best_sim:
            best, best_sim = entry, sim
    if best is not None and best_sim >= threshold:
        return best, best_sim
    return None, best_sim


def extract_and_store(trace: Mapping[str, Any], path: Path = ENTRIES_PATH) -> Entry | None:
    """Capture a trace. Returns the written Entry, or None when disabled/skipped."""
    if not auto_capture_enabled():
        return None

    task_type = str(trace.get("task_type") or "")
    if not task_type:
        return None

    signature, schema_hash = pattern_signature(task_type, trace.get("input_schema"))
    embedding = embed(signature)

    match, _sim = find_near_duplicate(embedding, path=path)
    if match is not None:
        match.hit_count += 1
        match.confidence = min(CONFIDENCE_CEILING, match.confidence + CONFIDENCE_NUDGE)
        match