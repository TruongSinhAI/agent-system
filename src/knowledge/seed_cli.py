"""kb seed — bootstrap an empty knowledge base from existing task history.

Sources:
  1. task records (last N days)      -> per-task-type "recipe" entries
  2. recurring parameter patterns    -> a single "conventions.md" entry
  3. domain terms in task payloads   -> a "glossary.json" entry

Outputs:
  data/kb/entries.jsonl   one JSON object per line
  data/kb/index.json      {version, built_at, counts, by_kind, by_trigger, entries:[{id, kind, trigger_pattern}]}

Usage:
  kb seed [--dry-run] [--since 30d] [--max-entries 500]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

KB_DIR = Path("data/kb")
ENTRIES_PATH = KB_DIR / "entries.jsonl"
INDEX_PATH = KB_DIR / "index.json"
TASKS_PATH = Path("data/tasks/records.jsonl")

DEFAULT_SINCE_DAYS = 30
DEFAULT_MAX_ENTRIES = 500
MIN_SUPPORT = 3          # a pattern must appear this many times to be kept
MIN_GLOSSARY_FREQ = 2

ENTRY_SCHEMA = (
    "id",
    "kind",
    "trigger_pattern",
    "content",
    "source_refs",
    "confidence",
    "created_at",
    "hit_count",
    "last_hit_at",
)

STOP_TERMS = {
    "the", "and", "for", "with", "from", "then", "when", "into", "onto",
    "true", "false", "null", "none", "args", "params", "payload", "task",
}


# --------------------------------------------------------------------------
# entry model
# --------------------------------------------------------------------------
@dataclass
class Entry:
    id: str
    kind: str
    trigger_pattern: str
    content: Any
    source_refs: list[str] = field(default_factory=list)
    confidence: float = 0.5
    created_at: str = ""
    hit_count: int = 0
    last_hit_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in ENTRY_SCHEMA}

    def validate(self) -> None:
        missing = [k for k in ENTRY_SCHEMA if not hasattr(self, k)]
        if missing:
            raise ValueError(f"entry {self.id} missing fields: {missing}")


def make_entry(kind: str, trigger_pattern: str, content: Any,
               source_refs: Iterable[str], confidence: float,
               now: datetime) -> Entry:
    return Entry(
        id=f"{kind}:{abs(hash((kind, trigger_pattern))) & 0xFFFFFFFF:08x}",
        kind=kind,
        trigger_pattern=trigger_pattern,
        content=content,
        source_refs=sorted(set(source_refs)),
        confidence=round(max(0.0, min(1.0, confidence)), 3),
        created_at=now.isoformat(),
        hit_count=0,
        last_hit_at=None,
    )


# --------------------------------------------------------------------------
# task record loading
# --------------------------------------------------------------------------
def parse_since(value: str, now: datetime) -> datetime:
    m = re.fullmatch(r"(\d+)([dwm])?", value.strip())
    if not m:
        raise argparse.ArgumentTypeError(
            f"--since must be like '30d', '12w', '1m' or an ISO date; got {value!r}"
        )
    n, unit = int(m.group(1)), m.group(2) or "d"
    delta = {"d": timedelta(days=n), "w": timedelta(weeks=n),
             "m": timedelta(days=30 * n)}[unit]
    return now - delta


def load_task_records(path: Path, since: datetime) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                print(f"warn: skipping malformed task record {path}:{lineno}",
                      file=sys.stderr)
                continue
            ts = rec.get("ts") or rec.get("created_at")
            if not ts:
                continue
            try:
                when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except ValueError:
                continue
            if when >= since:
                rec["_ref"] = f"{path}:{lineno}"
                rec["_when"] = when
                yield rec


# --------------------------------------------------------------------------
# source 1: recipes
# --------------------------------------------------------------------------
def build_recipes(records: list[dict]) -> list[Entry]:
    by_type: dict[str, list[dict]] = defaultdict(list)
    for rec in records:
        tt = rec.get("task_type")
        if tt:
            by_type[str(tt)].append(rec)

    now = datetime.now(timezone.utc)
    entries: list[Entry] = []
    for task_type, recs in by_type.items():
        seq = Counter()
        outcomes = Counter()
        durations: list[float] = []
        for r in recs:
            steps = r.get("tool_sequence") or r.get("steps") or []
            if steps:
                seq[" -> ".join(str(s) for s in steps)] += 1
            outcomes[str(r.get("outcome", "unknown"))] += 1
            if isinstance(r.get("duration_ms"), (int, float)):
                durations.append(float(r["duration_ms"]))

        dominant_seq, seq_hits = seq.most_common(1)[0] if seq else ("", 0)
        dominant_out, out_hits = outcomes.most_common(1)[0] if outcomes else ("unknown", 0)
        avg_ms = sum(durations) / len(durations) if durations else None
        total = len(recs)
        confidence = min(1.0, (seq_hits + out_hits) / max(2 * total, 1))

        content = {
            "task_type": task_type,
            "tool_sequence": dominant_seq.split(" -> ") if dominant_seq else [],
            "typical_args": _typical_args(recs),
            "avg_duration_ms": round(avg_ms, 1) if avg_ms is not None else None,
            "outcome": dominant_out,
            "observed_count": total,
        }
        entries.append(make_entry(
            kind="recipe",
            trigger_pattern=f"task_type == {task_type}",
            content=content,
            source_refs=(r["_ref"] for r in recs),
            confidence=confidence,
            now=now,
        ))
    return entries


def _typical_args(recs: list[dict]) -> dict:
    keys: dict[str, Counter] = defaultdict(Counter)
    for r in recs:
        for k, v in (r.get("args") or r.get("params") or {}).items():
            if isinstance(v, (str, int, float, bool)) or v is None:
                keys[k][json.dumps(v)] += 1
    return {k: json.loads(c.most_common(1)[0][0]) for k, c in keys.items() if c}


# --------------------------------------------------------------------------
# source 2: conventions.md
# --------------------------------------------------------------------------
def build_conventions(records: list[dict]) -> Entry | None:
    now = datetime.now(timezone.utc)
    by_key: dict[str, Counter] = defaultdict(Counter)
    refs: list[str] = []
    for r in records:
        for k, v in (r.get("args") or r.get("params") or {}).items():
            if isinstance(v, str) and len(v) > 1:
                by_key[k][v] += 1
                refs.append(r["_ref"])

    lines = ["# conventions", "",
             f"Derived from {len(records)} task records. "
             f"Only values seen >= {MIN_SUPPORT} times are listed