```python
"""Mine recurring tool-call sequences from the knowledge store and emit playbooks.

Usage:
    python -m cli.mine_playbooks --window 7d --min-support 5 --out knowledge/playbooks/
    python -m cli.mine_playbooks --window 7d --min-support 5 --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

DEFAULT_STORE = Path("knowledge") / "store.jsonl"
DEFAULT_OUT = Path("knowledge") / "playbooks"
EXAMPLE_COUNT = 3
INDEX_NAME = "INDEX.md"

_WINDOW_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_SLUG_RE = re.compile(r"[^a-z0-9]+")


# --------------------------------------------------------------------------- #
# CLI / window parsing
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    """Parse a human window spec such as ``7d``, ``12h``, ``30m`` or ``2w``."""
    match = _WINDOW_RE.match(spec or "")
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid window {spec!r}; expected e.g. 7d, 24h, 30m, 2w"
        )
    value = float(match.group(1))
    unit = match.group(2).lower()
    return timedelta(seconds=value * _UNIT_SECONDS[unit])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cli.mine_playbooks",
        description=(
            "Group store records by normalized tool_call_sequence and emit a "
            "Markdown playbook for every sequence seen at least --min-support times."
        ),
    )
    parser.add_argument(
        "--window",
        type=parse_window,
        default=timedelta(days=7),
        metavar="SPAN",
        help="only consider records newer than now-SPAN (default: 7d)",
    )
    parser.add_argument(
        "--min-support",
        type=int,
        default=5,
        metavar="N",
        help="minimum occurrences for a sequence to become a playbook (default: 5)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        metavar="DIR",
        help=f"output directory (default: {DEFAULT_OUT})",
    )
    parser.add_argument(
        "--store",
        type=Path,
        default=DEFAULT_STORE,
        metavar="FILE",
        help=f"jsonl knowledge store (default: {DEFAULT_STORE})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview candidate playbooks without writing anything",
    )
    return parser


# --------------------------------------------------------------------------- #
# Record normalization
# --------------------------------------------------------------------------- #
@dataclass
class Record:
    ts: Optional[datetime]
    task_signature: str
    tools: Tuple[str, ...]
    duration_s: Optional[float]
    token_cost: Optional[float]
    example: str
    raw: Dict[str, Any] = field(repr=False, default_factory=dict)


def _coerce_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return None


def _coerce_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _duration_seconds(record: Dict[str, Any]) -> Optional[float]:
    for key in ("duration_ms", "durationMs"):
        val = _coerce_float(record.get(key))
        if val is not None:
            return val / 1000.0
    for key in ("duration_s", "durationSec", "duration", "elapsed_s"):
        val = _coerce_float(record.get(key))
        if val is not None:
            return val
    return None


def _token_cost(record: Dict[str, Any]) -> Optional[float]:
    for key in ("token_cost", "tokens", "token_count", "total_tokens", "cost_tokens"):
        val = _coerce_float(record.get(key))
        if val is not None:
            return val
    usage = record.get("usage")
    if isinstance(usage, dict):
        for key in ("total_tokens", "tokens"):
            val = _coerce_float(usage.get(key))
            if val is not None:
                return val
    return None


def _normalize_tools(sequence: Any) -> Tuple[str, ...]:
    """Reduce a tool_call_sequence to ordered tool names, ignoring arg values."""
    if not isinstance(sequence, Sequence) or isinstance(sequence, (str, bytes)):
        return ()
    tools: List[str] = []
    for entry in sequence:
        if isinstance(entry, str):
            name = entry.strip()
        elif isinstance(entry, dict):
            name = str(
                entry.get("tool")
                or entry.get("name")
                or