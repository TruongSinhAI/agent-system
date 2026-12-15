```python
"""Knowledge-base seeder.

Mines completed task traces and promotes recurring, high-quality solutions
into ``knowledge/entries.jsonl``.

Runs nightly (see ``scripts/nightly.sh`` / the ``kb-nightly`` cron entry) and
manually via::

    kb mine --since 7d

For every completed task whose ``quality_score`` exceeds the threshold we
extract:

* a **task signature** -- normalized intent + ordered tool sequence,
* the **winning recipe** -- the prompt/parameter set of the best-scoring
  attempt for that task,
* the **tool call order** actually taken.

Entries are keyed by signature. Re-seeing a signature merges into the
existing entry (sample counts add, averages stay weighted) instead of
appending a duplicate line.

``SuccessPatternMiner`` is the post-task hook variant: it runs on *every*
completed task (successes are the only signal available, there are no
failures to learn from) and upserts a normalized record into
``knowledge/base.jsonl``, capped at one entry per ``(task_type, intent)``
pair with ``seen_count`` / ``last_seen`` so frequency is preserved.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KNOWLEDGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "knowledge")
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.jsonl")
BASE_PATH = os.path.join(KNOWLEDGE_DIR, "base.jsonl")

QUALITY_THRESHOLD = 0.72
MIN_SAMPLES = 3
CONFIDENCE_FLOOR = 0.35
CONFIDENCE_CEILING = 0.97

# Tokens that carry no signature value: ids, numbers, paths, uuids, timestamps.
_NOISE_PATTERNS = (
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
    re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?\b"),
    re.compile(r"(?:/[\w.\-]+)+"),
    re.compile(r"\b[0-9]+(?:\.[0-9]+)?\b"),
    re.compile(r"\b(?:0x)?[0-9a-f]{6,}\b"),
)

_STOPWORDS = frozenset(
    """a an the and or but if then than that this these those for from to of on in at by with
    without into onto over under per via please me my our your their its i we you it they
    do does did doing be been being am is are was were has have had will would can could
    should may must need needs want wants try trying use using""".split()
)


@dataclass
class Entry:
    signature: str
    winning_recipe: Dict[str, Any]
    avg_latency: float
    avg_cost: float
    confidence: float
    sample_count: int
    tool_order: List[str] = field(default_factory=list)
    last_seen: Optional[str] = None

    def to_json(self) -> Dict[str, Any]:
        return {
            "signature": self.signature,
            "winning_recipe": self.winning_recipe,
            "avg_latency": round(self.avg_latency, 4),
            "avg_cost": round(self.avg_cost, 6),
            "confidence": round(self.confidence, 4),
            "sample_count": self.sample_count,
            "tool_order": self.tool_order,
            "last_seen": self.last_seen,
        }


def normalize_intent(text: str) -> str:
    """Reduce a raw task intent to a stable signature fragment."""
    if not text:
        return ""
    out = text.lower()
    for pat in _NOISE_PATTERNS:
        out = pat.sub(" ", out)
    out = re.sub(r"[^\w\s]+", " ", out)
    tokens = [t for t in out.split() if t and t not in _STOPWORDS and len(t) > 1]
    return " ".join(tokens[:12])


def signature_of(intent: str, tool_calls: Sequence[str]) -> str:
    tools = "+".join(tool_calls) if tool_calls else "<none>"
    return f"{normalize_intent(intent)}::{tools}"


def parse_since(value: str, now: Optional[datetime] = None) -> datetime:
    """Parse ``7d`` / ``12h`` / ``30m`` / ISO-8601 into an aware cutoff."""
    now = now or datetime.now(timezone.utc)
    m = re.fullmatch(r"(\d+)\s*([smhdw])", value.strip().lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {
            "s": timedelta(seconds=n),
            "m": timedelta(minutes=n),
            "h": timedelta(hours=n),
            "d": timedelta(days=n),
            "w": timedelta(weeks=n),
        }[unit]
        return now - delta
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SystemExit(f"unparsable --since value: {value!r}")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_entries(path: str = ENTRIES_PATH) -> Dict[str, Entry]:
    entries: Dict[str, Entry] = {}
    if not os.path.exists(path):
        return entries
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            sig = rec.get("signature")
            if not sig:
                continue
            entries[sig] = Entry(
                signature=sig,
                winning_recipe=rec.get("winning_recipe", {}),
                avg_latency=float(rec.get("avg_latency", 0.0)),
                avg_cost=float(rec.get("avg_cost", 0.0)),
                confidence=float(rec.get("confidence", 0.0)),
                sample_count=int(rec.get("sample_count", 0)),
                tool_order=list(rec.get("tool_order", [])),
                last_seen=rec.get("last_seen"),
            )
    return entries


def merge(existing: Entry, incoming: Entry) -> Entry:
    """Fold a new observation into an existing entry, preserving counts."""
    total = existing.sample_count + incoming.sample_count
    existing.avg_latency = (
        existing.avg_latency * existing.sample_count + incoming.avg_latency * incoming.sample_count
    ) / total
    existing.avg_cost = (
        existing.avg_cost * existing.sample_count + incoming.avg_cost * incoming.sample_count
    ) / total
    existing.sample_count = total
    existing.confidence = confidence_for(existing.confidence, incoming.confidence, total)
    if incoming.winning_recipe.get("quality_score", 0.0) >= existing.winning_recipe.get(
        "quality_score", 0.0
    ):
        existing.winning_recipe = incoming.winning_recipe
    if incoming.tool_order and incoming.tool_order != existing.tool_order:
        existing.tool_order = incoming.tool_order
    existing.last_seen = incoming.last_seen or existing.last_seen
    return existing


def confidence_for(a: float, b: float, total: int) -> float:
    """Blend two confidence estimates, nudging toward the ceiling with volume."""
    blended = (a + b) / 2.0
    boost = min(0.15, 0.02 * total)
    return max(CONFIDENCE_FLOOR, min(CONFIDENCE_CEILING, blended + boost))


# --------------------------------------------------------------------------
# Post-task success miner
# --------------------------------------------------------------------------


def _args_schema(args: Any) -> Dict[str