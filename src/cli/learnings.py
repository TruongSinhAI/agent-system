"""`system learnings` — aggregate the knowledge base into a ranked learning report.

Usage:
    system learnings [--window 7d] [--min-seen 3] [--json]
    system learnings --promote <signature-id>
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_PATH = Path("src/kb/entries.yaml")
PROMOTED_PATH = Path("src/templates/promoted.yaml")

TOP_N = 10
DRIFT_THRESHOLD = 0.25
DEFAULT_WINDOW = "7d"
DEFAULT_MIN_SEEN = 3

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

_STOPWORDS = {
    "a", "an", "the", "to", "for", "and", "or", "of", "on", "in", "with",
    "please", "me", "my", "it", "this", "that", "run", "do", "make",
}

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_QUOTED_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


# --------------------------------------------------------------------------- #
# Signatures
# --------------------------------------------------------------------------- #
def normalize(text: str) -> str:
    text = _QUOTED_RE.sub("<str>", text.lower())
    text = _NUMBER_RE.sub("<n>", text)
    return re.sub(r"\s+", " ", text).strip()


def task_signature(text: str) -> str:
    """Stable, human-readable signature for a task description."""
    words = [w for w in _TOKEN_RE.findall(normalize(text)) if w not in _STOPWORDS]
    stem = "-".join(words[:6]) or "untitled-task"
    return stem


def short_id(signature: str) -> str:
    digest = abs(hash(signature)) % 0xFFFFFF
    return f"sig-{digest:06x}"


# --------------------------------------------------------------------------- #
# Window parsing
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    match = _WINDOW_RE.match(spec or "")
    if not match:
        raise ValueError(f"invalid window {spec!r}; expected e.g. 7d, 12h, 30m")
    return timedelta(seconds=int(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()])


def parse_since(value: str, now: datetime) -> datetime:
    return now - parse_window(value)


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #
@dataclass
class Signature:
    signature: str
    id: str
    count: int = 0
    durations: List[float] = field(default_factory=list)
    tokens: List[int] = field(default_factory=list)
    last_seen: Optional[datetime] = None

    @property
    def avg_duration(self) -> float:
        return statistics.fmean(self.durations) if self.durations else 0.0

    @property
    def median_duration(self) -> float:
        return statistics.median(self.durations) if self.durations else 0.0

    @property
    def avg_tokens(self) -> float:
        return statistics.fmean(self.tokens) if self.tokens else 0.0

    @property
    def drift(self) -> float:
        median = self.median_duration
        if median <= 0:
            return 0.0
        return (self.avg_duration - median) / median


def load_kb(path: Path = KB_PATH) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        import yaml  # type: ignore
    except ImportError:  # pragma: no cover
        yaml = None
    if yaml is None:
        return []
    data = yaml.safe_load(path.read_text()) or {}
    entries = data.get("entries", data) if isinstance(data, dict) else data
    return list(entries or [])


def aggregate(
    entries: Iterable[Dict[str, Any]],
    since: datetime,
) -> Dict[str, Signature]:
    buckets: Dict[str, Signature] = {}
    for entry in entries:
        ts = entry.get("timestamp")
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts)
        if ts is None or ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc) if ts else None
        if ts is not None and ts < since:
            continue

        sig = buckets.setdefault(
            task_signature(str(entry.get("task", ""))),
            Signature(signature=task_signature(str(entry.get("task", ""))), id=short_id(task_signature(str(entry.get("task", ""))))),
        )
        sig.count += 1
        if entry.get("duration") is not None:
            sig.durations.append(float(entry["duration"]))
        if entry.get("tokens") is not None:
            sig.tokens.append(int(entry["tokens"]))
        if ts and (sig.last_seen is None or ts > sig.last_seen):
            sig.last_seen = ts
    return buckets


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
def build_report(
    buckets: Dict[str, Signature],
    min_seen: int,
    top_n: int = TOP_N,
) -> Dict[str, Any]:
    ranked = sorted(buckets.values(), key=lambda s: s.count, reverse=True)[:top_n]
    promote_candidates = [s for s in buckets.values() if s.count >= min_seen]
    drifted = [s for s in buckets.values() if s.drift > DRIFT_THRESHOLD]

    def row(s: Signature) -> Dict[str, Any]:
        return {
            "id": s.id,
            "signature": s.signature,
            "count": s.count,
            "avg_duration_s": round(s.avg_duration, 3),
            "median_duration_s": round(s.median_duration, 3),
            "avg_tokens": round(s.avg_tokens, 1),
            "drift_pct": round(s.drift * 100, 1),
            "last_seen": s.last_seen.isoformat() if s.last_seen else None,
        }

    return {
        "window_start": None,
        "top_signatures": [row(s) for s in ranked],
        "promotion_candidates": [row(s) for s in promote_candidates],
        "drifted": [row(s) for s in drifted],
    }


def render(report: Dict[str, Any]) -> str:
    out: List[str] = ["system learnings", "=" * 60]

    out.append(f"\nTop {len(report['top_signatures'])} repeated task signatures")
    out.append(f"{'ID':<12}{'N':>4}{'avg s':>10}{'avg tok':>10}  signature")
    for row in report["top_signatures"]:
        out.append(
            f"{row['id']:<12}{row['count']:>4}{row['avg_duration_s']:>10.1f}"
            f"{row['avg_tokens']:>10.0f}  {row['signature']}"
        )

    out.append("\nPromotion candidates (cached template / shortcut handler)")
    if not report["promotion_candidates"]:
        out.append("  (none)")
    for row in report["promotion_candidates"]:
        out.append(f"