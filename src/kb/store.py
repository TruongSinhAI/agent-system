```python
#!/usr/bin/env python3
"""KB store with a self-maintaining lifecycle.

Lifecycle rules
---------------
* On every write, confidence is recomputed as:

      confidence = occurrences / (occurrences + 10) * exp(-age_days / 90)

* Entries whose confidence falls below 0.15 AND that have had no hit in the
  last 30 days are archived (appended) to ``data/kb/archive.jsonl`` and
  removed from the live store.
* Every retrieval records ``hit_count`` and ``last_hit_at``.

CLI
---
    kb add <key> [value]        write/update an entry (recomputes confidence)
    kb get <key>                retrieve an entry (records a hit)
    kb-stats                    entry count, hit rate, top 5 most-reused
    kb-archive                  force an archive sweep
"""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

KB_DIR = os.environ.get("KB_DIR", os.path.join("data", "kb"))
KB_FILE = os.path.join(KB_DIR, "kb.jsonl")
ARCHIVE_FILE = os.path.join(KB_DIR, "archive.jsonl")

# Lifecycle constants
CONFIDENCE_FLOOR = 0.15
IDLE_DAYS = 30
HALF_LIFE_DAYS = 90.0
OCCURRENCE_OFFSET = 10.0


def now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def age_days(entry: Dict[str, Any], ref: Optional[datetime] = None) -> float:
    created = _parse(entry.get("created_at"))
    if created is None:
        return 0.0
    ref = ref or now()
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return max(0.0, (ref - created).total_seconds() / 86400.0)


def compute_confidence(entry: Dict[str, Any], ref: Optional[datetime] = None) -> float:
    """confidence = occurrences / (occurrences + 10) * exp(-age_days / 90)"""
    occurrences = max(0, int(entry.get("occurrences", 0)))
    decay = math.exp(-age_days(entry, ref) / HALF_LIFE_DAYS)
    return round(occurrences / (occurrences + OCCURRENCE_OFFSET) * decay, 6)


def idle_days(entry: Dict[str, Any], ref: Optional[datetime] = None) -> float:
    last = _parse(entry.get("last_hit_at"))
    if last is None:
        return age_days(entry, ref)
    ref = ref or now()
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return max(0.0, (ref - last).total_seconds() / 86400.0)


def _ensure_dir() -> None:
    os.makedirs(KB_DIR, exist_ok=True)


def _append(path: str, record: Dict[str, Any]) -> None:
    _ensure_dir()
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _read_jsonl(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    out: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _write_jsonl(path: str, records: List[Dict[str, Any]]) -> None:
    _ensure_dir()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    os.replace(tmp, path)


def load() -> Dict[str, Dict[str, Any]]:
    return {e["key"]: e for e in _read_jsonl(KB_FILE) if "key" in e}


def save(entries: Dict[str, Dict[str, Any]]) -> None:
    _write_jsonl(KB_FILE, [entries[k] for k in sorted(entries)])


# ---------------------------------------------------------------- operations

def kb_add(key: str, value: Any = None) -> Dict[str, Any]:
    """Write an entry; recompute confidence on every write."""
    entries = load()
    ts = now().isoformat()
    entry = entries.get(key) or {
        "key": key,
        "created_at": ts,
        "occurrences": 0,
        "hit_count": 0,
        "last_hit_at": None,
    }
    entry["occurrences"] = int(entry.get("occurrences", 0)) + 1
    entry["updated_at"] = ts
    if value is not None:
        entry["value"] = value
    entry["confidence"] = compute_confidence(entry)
    entries[key] = entry
    save(entries)
    archived = sweep()
    return {"entry": entry, "archived": archived}


def kb_get(key: str) -> Optional[Dict[str, Any]]:
    """Retrieve an entry, recording hit_count + last_hit_at."""
    entries = load()
    entry = entries.get(key)
    if entry is None:
        return None
    entry["hit_count"] = int(entry.get("hit_count", 0)) + 1
    entry["last_hit_at"] = now().isoformat()
    entry["confidence"] = compute_confidence(entry)
    entries[key] = entry
    save(entries)
    return entry


def sweep() -> List[Dict[str, Any]]:
    """Archive entries with confidence < 0.15 and no hits in 30 days."""
    entries = load()
    ref = now()
    keep: Dict[str, Dict[str, Any]] = {}
    archived: List[Dict[str, Any]] = []
    for key, entry in entries.items():
        conf = compute_confidence(entry, ref)
        entry["confidence"] = conf
        if conf < CONFIDENCE_FLOOR and idle_days(entry, ref) > IDLE_DAYS:
            entry["archived_at"] = ref.isoformat()
            entry["archive_reason"] = (
                f"confidence {conf} < {CONFIDENCE_FLOOR} and idle "
                f"> {IDLE_DAYS}d"
            )
            archived.append(entry)
        else:
            keep[key] = entry
    if archived:
        for rec in archived:
            _append(ARCHIVE_FILE, rec)
        save(keep)
    return archived


def kb_stats() -> Dict[str, Any]:
    entries = list(load().values())
    total = len(entries)
    hit_entries = [e for e in entries if int(e.get("hit_count", 0)) > 0]
    total_hits = sum(int(e.get("hit_count", 0)) for e in entries)
    top = sorted(
        entries,
        key=lambda e: (-int(e.get("hit_count", 0)), -int(e.get("occurrences", 0))),
    )[:5]
    return {
        "entry_count": total,
        "hit_rate": round(len(hit_entries) / total, 4) if total else 0.0,
        "total_hits": total_hits,
        "top_reused": [
            {
                "key": e["key"],
                "hit_count": int(e.get("hit_count", 0)),
                "occurrences": int(e.get("occurrences", 0)),
                "confidence": e.get("confidence"),
            }
            for e in top
        ],
    }


# ---------------------------------------------------------------------- cli

def main(argv: List[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "add":
        if not rest:
            print("usage