"""Knowledge distillation and post-task capture for successful task traces.

Runs at the end of each day: the top-N highest-value successful task traces are
converted into reusable knowledge entries and appended to
``knowledge/entries.jsonl``.

An entry is only promoted once the same task signature has been solved at least
``min_count`` times (default 3), so only repeatedly-solved tasks become entries.

In addition, every completed task is captured immediately by
``KnowledgeCollector.capture``: a flat record of
{task_type, prompt_hash, tool_calls_used, latency_ms, token_count,
retry_count, final_answer_summary} is appended to the same store and indexed by
``task_type``.  ``KnowledgeCollector.backfill`` replays the last 7 days of run
logs through that hook so a fresh (0-entry) store starts with real data instead
of waiting for future runs.

``KnowledgePipeline`` is the automatic capture stage that runs after *every*
successful task.  It extracts (task_signature, tool_sequence,
params_that_worked, duration, token_cost) and upserts a structured entry with
schema {id, signature, category, steps[], outcome, confidence, first_seen,
last_seen, hit_count}.  Entries are deduplicated by a normalized signature
(lowercased, with digits, UUIDs and hashes replaced by placeholders), so
near-identical tasks merge into one entry and bump ``hit_count`` instead of
creating duplicates.  On first execution the pipeline seeds the knowledge base
from the last ``SEED_DAYS`` (30) days of successful runs.
"""

import hashlib
import json
import os
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

KNOWLEDGE_DIR = "knowledge"
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.jsonl")
RUN_LOG_DIR = os.path.join("logs", "runs")
BACKFILL_DAYS = 7
SEED_DAYS = 30
SUMMARY_LIMIT = 240

DEFAULT_CATEGORY = "uncategorized"
DEFAULT_OUTCOME = "success"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_args(arguments: Any) -> str:
    try:
        blob = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        blob = repr(arguments)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _prompt_hash(prompt: Any) -> str:
    return hashlib.sha256(str(prompt or "").encode("utf-8")).hexdigest()[:16]


def _summarize(answer: Any, limit: int = SUMMARY_LIMIT) -> str:
    text = " ".join(str(answer or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _tool_calls(trace: Dict[str, Any]) -> List[str]:
    sequence = trace.get("tool_sequence") or trace.get("tool_calls") or []
    return [str(t) for t in sequence]


def _signature(task: Dict[str, Any]) -> str:
    name = task.get("name") or task.get("task_signature") or "unknown"
    return str(name)


def _steps(trace: Dict[str, Any]) -> List[str]:
    return [str(s) for s in trace.get("tool_sequence", [])]


def _date_from_name(name: str) -> Optional[date]:
    stem = os.path.splitext(name)[0]
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(stem, fmt).date()
        except ValueError:
            continue
    return None


def _recent_run_logs(directory: str, days: int) -> List[str]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date()
    if not os.path.isdir(directory):
        return []
    paths = []
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".jsonl"):
            continue
        day = _date_from_name(name)
        if day is not None and day < cutoff:
            continue
        paths.append(os.path.join(directory, name))
    return paths


# ---------------------------------------------------------------------------
# Signature normalization / deduplication
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HASH_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_TOKEN_RE = re.compile(r"\b(?:sk|pk|ghp|xox[baprs])-[A-Za-z0-9]+\b")
_DIGITS_RE = re.compile(r"\d+")
_WS_RE = re.compile(r"\s+")


def normalize_signature(signature: Any) -> str:
    """Collapse a task signature to a deduplication key.

    Lowercases the signature and replaces UUIDs, long hashes, API tokens and
    bare numbers with placeholders so that near-identical tasks map to the same
    key and merge into a single knowledge entry.
    """
    text = _WS_RE.sub(" ", str(signature or "").strip().lower())
    text = _UUID_RE.sub("<uuid>", text)
    text = _HASH_RE.sub("<hash>", text)
    text = _TOKEN_RE.sub("<token>", text)
    text = _DIGITS_RE.sub("<n>", text)
    return text or "<unknown>"


def _entry_id(normalized: str) -> str:
    return "kb-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Structured knowledge entry
# ---------------------------------------------------------------------------


@dataclass
class KnowledgeEntry:
    id: str
    signature: str
    category: str = DEFAULT_CATEGORY
    steps: List[str] = field(default_factory=list)
    outcome: str = DEFAULT_OUTCOME
    confidence: float = 0.5
    first_seen: str = field(default_factory=_now)
    last_seen: str = field(default_factory=_now)
    hit_count: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "KnowledgeEntry":
        return cls(
            id=str(raw.get("id") or _entry_id(normalize_signature(raw.get("signature")))),
            signature=str(raw.get("signature") or "<unknown>"),
            category=str(raw.get("category") or DEFAULT_CATEGORY),
            steps=[str(s) for s in (raw.get("steps") or [])],
            outcome=str(raw.get("outcome") or DEFAULT_OUTCOME),
            confidence=float(raw.get("confidence") or 0.5),
            first_seen=str(raw.get("first_seen") or _now()),
            last_seen=str(raw.get("last_seen") or _now()),
            hit_count=int(raw.get("hit_count") or 1),
        )


# ---------------------------------------------------------------------------
# Automatic capture pipeline
# ---------------------------------------------------------------------------


class KnowledgePipeline:
    """Capture one structured entry per successful task, deduplicated by signature."""

    def __init__(
        self,
        path: str = ENTRIES_PATH,
