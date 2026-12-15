"""`kb-stats` CLI command.

Prints knowledge-base health statistics:

* entry count by type (``failure``, ``success_pattern``, ``fact``)
* top 10 retrieved-entry hit counts
* retrieval precision proxy (share of retrieved entries cited in the final answer)
* stale entries (never retrieved in the last 30 days)
* duplicate / near-duplicate clusters

Register with::

    from src.cli.commands.kb_stats import register
    register(subparsers)

and invoke as::

    kb-stats [--window 7d] [--json] [--stale-window 30d] [--top 10]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ENTRY_TYPES: Tuple[str, ...] = ("failure", "success_pattern", "fact")

DEFAULT_WINDOW = "7d"
DEFAULT_STALE_WINDOW = "30d"
DEFAULT_TOP_N = 10
NEAR_DUP_THRESHOLD = 0.85

_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# --------------------------------------------------------------------------- #
# window parsing
# --------------------------------------------------------------------------- #
def parse_window(value: str) -> timedelta:
    """Parse a human window such as ``7d``, ``24h``, ``30m`` or ``1w``."""
    text = (value or "").strip().lower()
    if not text:
        raise ValueError("empty window")
    if text[-1] in _UNIT_SECONDS:
        unit, number = text[-1], text[:-1]
    else:
        unit, number = "d", text
    try:
        amount = float(number)
    except ValueError as exc:  # pragma: no cover - argparse surfaces this
        raise ValueError(f"invalid window {value!r}") from exc
    if amount <= 0:
        raise ValueError(f"window must be positive: {value!r}")
    return timedelta(seconds=amount * _UNIT_SECONDS[unit])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _to_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


# --------------------------------------------------------------------------- #
# entry access helpers (tolerate objects and mappings)
# --------------------------------------------------------------------------- #
def _get(entry: Any, key: str, default: Any = None) -> Any:
    if isinstance(entry, Mapping):
        return entry.get(key, default)
    return getattr(entry, key, default)


def _entry_id(entry: Any) -> str:
    for key in ("id", "entry_id", "key", "uuid"):
        value = _get(entry, key)
        if value:
            return str(value)
    return str(id(entry))


def _entry_type(entry: Any) -> str:
    return str(_get(entry, "type", _get(entry, "kind", "unknown")) or "unknown")


def _entry_text(entry: Any) -> str:
    for key in ("text", "content", "body", "summary", "value", "pattern"):
        value = _get(entry, key)
        if isinstance(value, str) and value:
            return value
    return ""


def _retrieved_events(entry: Any) -> List[datetime]:
    raw = _get(entry, "retrieved_at") or _get(entry, "retrievals") or _get(entry, "hits")
    if raw is None:
        single = _get(entry, "last_retrieved_at")
        return [_to_datetime(single)] if single else []
    if isinstance(raw, (datetime, int, float, str)):
        single = _to_datetime(raw)
        return [single] if single else []
    out: List[datetime] = []
    for item in raw or []:
        parsed = _to_datetime(item)
        if parsed:
            out.append(parsed)
    return out


def _hit_count(entry: Any) -> int:
    explicit = _get(entry, "hit_count") or _get(entry, "retrieval_count")
    if isinstance(explicit, int):
        return explicit
    return len(_retrieved_events(entry))


def _cited(entry: Any) -> bool:
    value = _get(entry, "cited")
    if value is not None:
        return bool(value)
    citations = _get(entry, "citations")
    if citations is not None:
        try:
            return len(citations) > 0
        except TypeError:
            return bool(citations)
    return bool(_get(entry, "cited_in_answer", False))


# --------------------------------------------------------------------------- #
# statistics
# --------------------------------------------------------------------------- #
@dataclass
class Stats:
    window: str
    generated_at: str
    total_entries: int
    by_type: Dict[str, int] = field(default_factory=dict)
    top_retrieved: List[Dict[str, Any]] = field(default_factory=list)
    retrievals_in_window: int = 0
    citations_in_window: int = 0
    precision_proxy: Optional[float] = None
    stale_entries: List[Dict[str, Any]] = field(default_factory=list)
    stale_count: int = 0
    stale_window: str = DEFAULT_STALE_WINDOW
    duplicate_clusters: List[Dict[str, Any]] = field(default_factory=list)
    duplicate_entry_count: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "window": self.window,
            "generated_at": self.generated_at,
            "total_entries": self.total_entries,
            "by_type": self.by_type,
            "top_retrieved": self.top_retrieved,
            "retrievals_in_window": self.retrievals_in_window,
            "citations_in_window": self.citations_in_window,
            "precision_proxy": self.precision_proxy,
            "stale_window": self.stale_window,
            "stale_count": self.stale_count,
            "stale_entries": self.stale_entries,
            "duplicate_clusters": self.duplicate_clusters,
            "duplicate_entry_count": self.duplicate_entry_count,
        }


def _tokenize(text: str) -> set:
    return {t for t in "".join(c if c.isalnum() else " " for c in text.lower()).split() if len(t) > 2}


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b