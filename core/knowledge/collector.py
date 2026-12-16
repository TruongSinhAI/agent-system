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

``AutoIngestion`` is the end-of-day pass that converts the successful task
traces of the day (153 tasks in the current run) into one JSON file per
signature under ``knowledge/entries/``.  Each trace contributes
(task_signature, tool_sequence, params, duration, outcome) and is written as a
structured entry {id, signature_hash, intent, steps[], tools[],
avg_duration_ms, success_count, last_used}.  Entries are deduplicated by
``signature_hash``, so repeated identical tasks collapse into a single file
whose ``success_count`` is incremented and whose ``last_used`` is refreshed.
The pass seeds the currently-empty store from the last ``BACKFILL_DAYS`` (7)
days of traces instead of waiting for future data.

``PostTaskWriter`` is the automatic post-task writer: it appends exactly one
structured record per completed task to the knowledge base, with schema
{task_id, timestamp, task_type, prompt_hash, tools_invoked, steps, duration_ms,
tokens, success, retry_count, output_signature}.  It is hooked into the task
executor's ``finally``-block via ``PostTaskWriter.install(executor)`` (or
``PostTaskWriter.record(task)``), so it fires on *every* run -- successes and
failures alike -- rather than only on failures.  ``PostTaskWriter.backfill``
replays the last ``BACKFILL_DAYS`` (7) days of execution logs through the same
writer so the 159 daily tasks stop being lost.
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
INGEST_DIR = os.path.join(KNOWLEDGE_DIR, "entries")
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


def _normalize_signature(signature