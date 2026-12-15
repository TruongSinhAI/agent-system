```python
"""`agent kb` — knowledge-base curation commands.

Adds three subcommands to the agent CLI:

    agent kb promote --min-count 5 --min-success 0.95 [--task-type TYPE] [--dry-run]
    agent kb audit [--days N]
    agent kb prune --stale-days 60 [--dry-run]

`promote` mines data/knowledge/success_traces.jsonl for repeated winning
strategies and distils each sufficiently-supported cluster into a knowledge
entry under data/knowledge/entries/*.md.  `audit` reports entries whose
`last_validated` timestamp is old, and `prune` archives them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

DATA_ROOT = Path("data")
KB_DIR = DATA_ROOT / "knowledge"
TRACES_PATH = KB_DIR / "success_traces.jsonl"
ENTRIES_DIR = KB_DIR / "entries"
ARCHIVE_DIR = KB_DIR / "archive"
PROMOTE_INDEX = KB_DIR / "promotions.jsonl"

DEFAULT_MIN_COUNT = 5
DEFAULT_MIN_SUCCESS = 0.95
AUDIT_STALE_DAYS = 30
PRUNE_STALE_DAYS = 60

FRONTMATTER_DELIM = "---"


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = value.strip().rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def slugify(text: str, max_len: int = 48) -> str:
    out = []
    for ch in text.lower():
        if ch.isalnum():
            out.append(ch)
        elif ch in "-_ " and (not out or out[-1] != "-"):
            out.append("-")
    slug = "".join(out).strip("-") or "entry"
    return slug[:max_len].rstrip("-")


def short_hash(*parts: str) -> str:
    digest = hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()
    return digest[:8]


def mode_or_none(values: Sequence[Any]) -> Optional[Any]:
    """Most common value; ties are broken by first appearance order."""
    if not values:
        return None
    counts = Counter(values)
    top = max(counts.values())
    for value in values:
        if counts[value] == top:
            return value
    return None


def mean(values: Iterable[float], digits: int = 2) -> float:
    vals = list(values)
    if not vals:
        return 0.0
    return round(sum(vals) / len(vals), digits)


def fmt_duration(ms: float) -> str:
    if ms >= 1000:
        return f"{ms / 1000:.2f}s"
    return f"{ms:.0f}ms"


# --------------------------------------------------------------------------- #
# Trace loading & clustering
# --------------------------------------------------------------------------- #


@dataclass
class Trace:
    task_type: str
    signature: str
    tools: Tuple[str, ...]
    success: bool
    duration_ms: float = 0.0
    tokens: int = 0
    slots: Dict[str, Any] = field(default_factory=dict)
    ts: Optional[datetime] = None
    run_id: str = ""


def _coerce_ts(raw: Any) -> Optional[datetime]:
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw, tz=timezone.utc)
    return parse_iso(str(raw) if raw is not None else None)


def derive_signature(record: Dict[str, Any]) -> str:
    """Explicit signature wins; otherwise build one from task type + slot shape."""
    explicit = record.get("task_signature") or record.get("signature")
    if explicit:
        return str(explicit).strip()
    task_type = str(record.get("task_type") or record.get("task") or "unknown-task")
    slots = record.get("input_slots") or record.get("slots") or {}
    slot_shape = ",".join(sorted(str(k) for k in slots)) if isinstance(slots, dict) else ""
    return f"{slugify(task_type)}[{slot_shape}]" if slot_shape else f"{slugify(task_type)}[*]"


def load_traces(path: Path = TRACES_PATH) -> Iterator[Trace]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as