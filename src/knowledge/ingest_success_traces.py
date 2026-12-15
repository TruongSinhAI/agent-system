"""Nightly success-trace ingestion pipeline.

Unlike the failure-only learner (which mines FAILED traces for anti-patterns),
this pipeline mines COMPLETED task traces for reusable knowledge.

For each completed task trace it extracts:

    (task_signature, tool_sequence, prompt_template, duration, token_cost)

and emits a knowledge-base entry when the same signature has occurred
>= 3 times within a 7-day window.

KB entry schema:

    {
        "id": <str>,
        "kind": "pattern",
        "signature": <str>,
        "canonical_steps": [<str>, ...],
        "avg_latency_ms": <int>,
        "avg_tokens": <int>,
        "hit_count": <int>,
        "last_seen": <iso8601 str>,
        "confidence": <float>
    }

Entries are appended to ``knowledge/patterns.jsonl``.  A dedupe key is derived
from the *normalized* signature, so a repeat of an already-known pattern
increments ``hit_count`` (and refreshes ``last_seen`` / rolling averages)
instead of creating a duplicate line.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

TRACE_GLOB_DIR = os.environ.get("TRACE_DIR", "traces/completed")
KB_PATH = os.environ.get("KB_PATH", "knowledge/patterns.jsonl")

MIN_OCCURRENCES = 3          # >= 3 occurrences in the window
WINDOW_DAYS = 7              # ... within 7 days
CONFIDENCE_FLOOR = 0.5
CONFIDENCE_CEIL = 0.99
KIND = "pattern"

# --------------------------------------------------------------------------
# Signature normalization / dedupe key
# --------------------------------------------------------------------------

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_TOKEN_NOISE = re.compile(r"\b(the|a|an|to|of|for|and|or|on|in)\b")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_HEX = re.compile(r"\b0x[0-9a-f]+\b")
_NUM = re.compile(r"\b\d+(?:\.\d+)?\b")


def normalize_signature(signature: str) -> str:
    """Reduce a raw task signature to a canonical, comparison-safe form."""
    s = unicodedata.normalize("NFKC", signature or "").casefold()
    s = _UUID.sub("<id>", s)
    s = _HEX.sub("<hex>", s)
    s = _NUM.sub("<n>", s)
    s = _TOKEN_NOISE.sub(" ", s)
    s = _NON_ALNUM.sub(" ", s).strip()
    return re.sub(r"\s+", " ", s)


def dedupe_key(normalized_signature: str) -> str:
    """Stable dedupe key for a normalized signature."""
    return hashlib.sha1(normalized_signature.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# Trace extraction
# --------------------------------------------------------------------------


@dataclass
class TraceRecord:
    task_id: str
    status: str
    signature: str
    tool_sequence: list[str]
    prompt_template: str
    duration_ms: int
    token_cost: int
    completed_at: datetime


@dataclass
class PatternBucket:
    signature: str
    key: str
    hits: int = 0
    total_latency_ms: int = 0
    total_tokens: int = 0
    last_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    step_counts: dict[str, int] = field(default_factory=dict)


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def extract_record(trace: dict) -> TraceRecord | None:
    """Pull the five fields of interest out of a raw completed trace."""
    if trace.get("status") != "COMPLETED":
        return None
    steps = [str(s) for s in (trace.get("tool_sequence") or [])]
    return TraceRecord(
        task_id=str(trace.get("task_id") or trace.get("id") or ""),
        status="COMPLETED",
        signature=str(trace.get("task_signature") or trace.get("signature") or ""),
        tool_sequence=steps,
        prompt_template=str(trace.get("prompt_template") or ""),
        duration_ms=int(trace.get("duration_ms") or trace.get("duration") or 0),
        token_cost=int(trace.get("token_cost") or trace.get("tokens") or 0),
        completed_at=_parse_ts(
            trace.get("completed_at") or trace.get("ts") or _now().isoformat()
        ),
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def iter_traces(directory: str) -> Iterator[dict]:
    if not os.path.isdir(directory):
        return
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                yield json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[warn] skipping {path}: {exc}", file=sys.stderr)


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------


def canonical_steps(step_counts: dict[str, int]) -> list[str]:
    """Most-frequent-first ordering of the observed tool sequence."""
    return [step for step, _ in sorted(step_counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def confidence(hits: int, step_counts: dict[str, int], total_steps: int) -> float:
    """Blend occurrence count with agreement across observed step orders."""
    if hits <= 0:
        return 0.0
    count_term = min(1.0, hits / 10.0)
    agreement = 0.0
    if total_steps > 0 and step_counts:
        agreement = max(step_counts.values()) / total_steps
    raw = 0.6 * count_term + 0.4 * agreement
    return round(max(CONFIDENCE_FLOOR, min(CONFIDENCE_CEIL, raw)), 4)


def ingest(traces: Iterable[dict], now: datetime | None = None) -> list[dict]:
    """Aggregate COMPLETED traces into pattern buckets, dropping weak ones."""
    now = now or _now()
    cutoff = now - timedelta(days=WINDOW_DAYS)
    buckets: dict[str, PatternBucket] = {}

    for raw in traces:
        rec = extract_record(raw)
        if rec is None or rec.completed_at < cutoff:
            continue
        norm = normalize_signature(rec.signature)
        if not norm:
            continue
        key = dedupe_key(norm)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = buckets[key] = PatternBucket(signature=norm, key=key)
        bucket.hits += 1
        bucket.total_latency_ms += rec.duration_ms
        bucket.total_tokens += rec.token_cost
        bucket.last_seen = max(bucket.last_seen, rec.completed_at)
        for step in rec.tool_sequence:
            bucket.step_counts[step] = bucket.step_counts.get(step, 0) + 1

    emitted: list[dict] = []
    for bucket in buckets.values():
        if bucket.hits < MIN_OCCURRENCES:
            continue
        total_steps = sum(bucket.step_counts.values())
        emitted.append(
            {
                "id": f"pat_{bucket.key}",
                "kind": KIND,
                "signature": bucket.signature,
                "canonical_steps": canonical_steps(bucket.step_counts),
                "avg_latency_ms": round(bucket.total_latency_ms / bucket.hits),
                "avg_tokens": round(bucket.total_tokens / bucket.hits),
                "hit_count": bucket.hits,
                "last_seen":