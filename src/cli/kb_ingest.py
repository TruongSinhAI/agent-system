```python
#!/usr/bin/env python3
"""kb -- knowledge base CLI for the task runner.

Commands
--------
kb ingest --since 7d [--dry-run] [--dedupe]
    Scan task logs, normalize each completed task into the knowledge record
    schema, deduplicate by (prompt_hash, tool_chain) and append the result to
    knowledge/base.jsonl.

kb stats
    Print entry count, growth rate, top task types and average reuse count per
    entry.

Both commands are registered on the main argparse entrypoint, and the task
runner exposes ``--auto-ingest`` so ingestion runs on task completion.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Paths / constants
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent
LOG_DIR = REPO_ROOT / "logs" / "tasks"
KNOWLEDGE_DIR = REPO_ROOT / "knowledge"
KNOWLEDGE_FILE = KNOWLEDGE_DIR / "base.jsonl"

SCHEMA_VERSION = 1

# Relative-time suffixes accepted by --since.
_DURATION_RE = re.compile(r"^(\d+)([smhdw])$")
_DURATION_UNITS = {
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


# --------------------------------------------------------------------------
# Knowledge record schema
# --------------------------------------------------------------------------


@dataclass
class KnowledgeRecord:
    """Normalized knowledge record written to knowledge/base.jsonl."""

    record_id: str
    prompt_hash: str
    tool_chain: List[str]
    task_type: str
    prompt: str
    created_at: str
    ingested_at: str
    duration_s: float
    success: bool
    reuse_count: int = 0
    source_log: str = ""
    schema_version: int = SCHEMA_VERSION
    tags: List[str] = field(default_factory=list)

    def dedupe_key(self) -> Tuple[str, str]:
        return (self.prompt_hash, "|".join(self.tool_chain))

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def parse_since(value: str) -> datetime:
    """Parse a --since value: '7d', '36h', '2w', an ISO date, or 'all'."""
    if value.strip().lower() in {"all", "never", "0"}:
        return datetime(time.time() - 10 * 366 * 86400, tzinfo=timezone.utc)

    m = _DURATION_RE.match(value.strip())
    if m:
        amount, unit = int(m.group(1)), m.group(2)
        return datetime.now(timezone.utc) - amount * _DURATION_UNITS[unit]

    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --since value {value!r}: use 7d / 36h / 2w or an ISO date"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.strip().encode("utf-8")).hexdigest()[:16]


def normalize_tool_chain(raw: Iterable[str]) -> List[str]:
    """Lowercase, strip, drop empties and collapse consecutive duplicates."""
    chain: List[str] = []
    for item in raw:
        name = str(item).strip().lower()
        if not name or name == chain[-1]:
            continue
        chain.append(name)
    return chain


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Log scanning / normalization
# --------------------------------------------------------------------------


def iter_task_logs(log_dir: Path, since: datetime) -> Iterator[Path]:
    if not log_dir.is_dir():
        return
    for path in sorted(log_dir.glob("*.jsonl")):
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime >= since:
            yield path


def normalize_log_entry(entry: dict, source: Path) -> Optional[KnowledgeRecord]:
    """Map one raw task-log entry onto the knowledge record schema."""
    if not isinstance(entry, dict):
        return None
    if entry.get("event") not in (None, "task_complete", "complete", "done"):
        return None

    prompt = str(entry.get("prompt") or entry.get("request") or "").strip()
    if not prompt:
        return None

    tools = entry.get("tool_chain") or entry.get("tools") or []
    if isinstance(tools, str):
        tools = [t for t in re.split(r"[,\s>]+", tools) if t]

    ts = entry.get("timestamp") or entry.get("ts") or entry.get("finished_at")
    if isinstance(ts, (int, float)):
        created = float(ts)
    else:
        try:
            created = datetime.fromisoformat(str(ts)).timestamp()
        except (TypeError, ValueError):
            created = time.time()

    record = KnowledgeRecord(
        record_id=f"kb-{prompt_hash(prompt)}-{abs(hash(tuple(tools))) % 10**8:08d}",
        prompt_hash=prompt_hash(prompt),
        tool_chain=normalize_tool_chain(tools),
        task_type=str(entry.get("task_type") or entry.get("type") or "unknown"),
        prompt=prompt,
        created_at=iso(created),
        ingested_at=iso(time.time()),
        duration_s=float(entry.get("duration_s") or entry.get("duration") or 0.0),
        success=bool(entry.get("success", True)),
        source_log=str(source),
        tags=[str(t) for t in (entry.get("tags") or [])],
    )
    return record


def scan_logs(log_dir: Path, since: datetime) -> Iterator[KnowledgeRecord]:
    for path in iter_task_logs(log_dir, since):
        with path.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    print(f"warn: {path.name}:{lineno}: bad JSON, skipped", file=sys.stderr)
                    continue
                record = normalize_log_entry(entry, path)
                if record is not None:
                    yield record


# --------------------------------------------------------------------------
# Store: load / dedupe / append
# --------------------------------------------------------------------------


def load_store(path: Path = KNOWLEDGE_FILE) -> List[KnowledgeRecord]:
    if not path.is_file():
        return []
    records: List[KnowledgeRecord] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            data.setdefault("schema_version", SCHEMA_VERSION)
            data.setdefault("tags", [])
            records.append(KnowledgeRecord(**data))
    return records


def dedupe(
    existing: Sequence[KnowledgeRecord],
    incoming: Iterable[KnowledgeRecord],
) -> Tuple[List[KnowledgeRecord], int]:
    """Merge incoming records into existing, keyed by prompt_hash + tool_chain."""
    index = {rec.dedupe_key(): rec for rec in existing}
    merged: List[KnowledgeRecord] = list(existing)
    added = 0
    for rec in incoming:
        key = rec.dedupe_key()
        if key in index:
            current = index[key]
            current.reuse_count += 1
            if rec