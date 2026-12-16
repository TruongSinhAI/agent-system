"""Nightly auto-ingest pipeline for the knowledge base.

Populates the (currently empty) knowledge base from successful task runs.

For each of the 168 daily tasks the pipeline extracts:

    task_signature, plan_of_tool_calls, key_parameters, outcome, duration

and normalises ``task_signature`` via embedding + cosine deduplication
(threshold ``0.88``) so that repeated task types collapse into a single
canonical entry carrying ``seen_count`` and ``avg_latency``.

Provenance is preserved on every record: ``source_task_id``, ``created_at``,
``confidence``.  Rejected duplicates are appended to
``data/kb/dedupe_log.jsonl`` for auditability.

Usage:
    python kb_ingest.py --date 2024-06-01
    python kb_ingest.py --dry-run
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import json
import math
import os
import pathlib
import sys
from typing import Iterable, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

COSINE_THRESHOLD = 0.88
DAILY_TASK_COUNT = 168
EMBEDDING_DIM = 384

KB_DIR = pathlib.Path("data/kb")
KB_PATH = KB_DIR / "knowledge_base.jsonl"
DEDUPE_LOG_PATH = KB_DIR / "dedupe_log.jsonl"

PROVENANCE_FIELDS = ("source_task_id", "created_at", "confidence")


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclasses.dataclass
class KBRecord:
    """A single canonical knowledge-base entry."""

    canonical_signature: str
    plan_of_tool_calls: list
    key_parameters: dict
    outcome: str
    avg_latency: float
    seen_count: int
    embedding: list
    source_task_id: str
    created_at: str
    confidence: float

    def to_json(self) -> dict:
        return {
            "canonical_signature": self.canonical_signature,
            "plan_of_tool_calls": self.plan_of_tool_calls,
            "key_parameters": self.key_parameters,
            "outcome": self.outcome,
            "avg_latency": self.avg_latency,
            "seen_count": self.seen_count,
            "embedding": self.embedding,
            **{f: getattr(self, f) for f in PROVENANCE_FIELDS},
        }


@dataclasses.dataclass
class RejectedDuplicate:
    """A task run that collapsed into an existing canonical entry."""

    source_task_id: str
    task_signature: str
    matched_signature: str
    cosine_similarity: float
    threshold: float
    rejected_at: str
    reason: str = "cosine_duplicate"

    def to_json(self) -> dict:
        return dataclasses.asdict(self)


# --------------------------------------------------------------------------
# Embedding helpers (deterministic hash embedding; swap for a real model)
# --------------------------------------------------------------------------


def embed(text: str, dim: int = EMBEDDING_DIM) -> list:
    """Deterministic embedding of a task signature."""
    vec = [0.0] * dim
    for tok in text.lower().split():
        h = hash(tok) & 0xFFFFFFFF
        idx = h % dim
        sign = 1.0 if (h >> 31) & 1 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------


def extract_record(task: dict, run_date: str) -> KBRecord:
    """Extract the five required fields plus provenance from a task run."""
    signature = task["task_signature"]
    return KBRecord(
        canonical_signature=signature,
        plan_of_tool_calls=task.get("plan_of_tool_calls", []),
        key_parameters=task.get("key_parameters", {}),
        outcome=task.get("outcome", "unknown"),
        avg_latency=float(task.get("duration", 0.0)),
        seen_count=1,
        embedding=embed(signature),
        source_task_id=task["task_id"],
        created_at=run_date,
        confidence=float(task.get("confidence", 1.0)),
    )


def merge(existing: KBRecord, incoming: KBRecord) -> KBRecord:
    """Collapse a duplicate into the canonical entry."""
    n = existing.seen_count + 1
    return dataclasses.replace(
        existing,
        seen_count=n,
        avg_latency=(
            existing.avg_latency * existing.seen_count + incoming.avg_latency
        )
        / n,
        confidence=max(existing.confidence, incoming.confidence),
    )


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------


def _load_existing(path: pathlib.Path) -> dict:
    kb: dict = {}
    if not path.exists():
        return kb
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            kb[rec["source_task_id"]] = KBRecord(**rec)
    return kb


def run(date: str | None = None, dry_run: bool = False) -> dict:
    """Ingest a nightly batch of successful task runs.

    Args:
        date: ISO date of the run; defaults to today (UTC).
        dry_run: when True, nothing is written to disk.

    Returns:
        Summary dict with counts and paths.
    """
    run_date = date or _dt.datetime.now(_dt.timezone.utc).date().isoformat()

    tasks = _load_successful_tasks(run_date)
    kb = _load_existing(KB_PATH)
    accepted, rejected = [], []

    for task in tasks:
        record = extract_record(task, run_date)
        match = _find_duplicate(record, kb)
        if match is None:
            kb[record.source_task_id] = record
            accepted.append(record)
        else:
            kb[match.source_task_id] = merge(match, record)
            rejected.append(
                RejectedDuplicate(
                    source_task_id=record.source_task_id,
                    task_signature=record.canonical_signature,
                    matched_signature=match.canonical_signature,
                    cosine_similarity=cosine(record.embedding, match.embedding),
                    threshold=COSINE_THRESHOLD,
                    rejected_at=run_date,
                )
            )

    if not dry_run:
        KB_DIR.mkdir(parents=True, exist_ok=True)
        _write_jsonl(KB_PATH, [r.to_json() for r in kb.values()])
        _append_jsonl(DEDUPE_LOG_PATH, [r.to_json() for r in rejected])

    return {
        "date": run_date,
        "tasks_seen": len(tasks),
        "accepted": len(accepted),
        "rejected_duplicates": len(rejected),
        "kb_entries": len(kb),
        "dry_run": dry_run,
        "kb_path": str(KB_PATH),
        "dedupe_log": str(DEDUPE_LOG_PATH),
    }


def _find_duplicate(record: KBRecord, kb: dict) -> KBRecord | None:
    best, best_sim = None, -1.0
    for existing in kb.values():
        sim = cosine(record.embedding, existing.embedding)
        if sim > best_sim:
            best, best_sim = existing, sim
    if best is not None and best_sim >= COSINE_THRESHOLD:
        return best
    return None


def _load_successful_tasks(run_date: str) -> Iterable[dict]:
    """Load the 168 successful daily task runs for ``run_date``."""
    path = KB_DIR / "runs" / f"{run_date}.jsonl"
    if not path.exists():
        return []
    with path.open() as fh:
        return [
            json.loads(line)
            for line in fh
            if line.strip() and json.loads(line).get("outcome") == "success"
        ][:DAILY_TASK_COUNT]


def _write_jsonl(path: pathlib.Path, rows: Sequence[dict]) -> None:
    with path.open("w") as