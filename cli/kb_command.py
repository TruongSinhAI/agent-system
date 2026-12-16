"""Command line interface for the knowledge-base (kb) tool.

Registers the ``kb`` subcommand group which exposes curation operations over
the local knowledge store:

    kb list [--tag X] [--sort hits|confidence|recent] --limit N
    kb show <id>
    kb promote <id> --confidence 0.95
    kb demote <id>
    kb prune --below-confidence 0.3 --older-than 90d [--apply]
    kb export --format md > docs/kb.md
    kb stats
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

DEFAULT_KB_HOME = Path(os.environ.get("KB_HOME", str(Path.home() / ".kb")))
DEFAULT_LIMIT = 20
DEFAULT_PRUNE_CONFIDENCE = 0.3
DEFAULT_PRUNE_AGE = "90d"
DEFAULT_PROMOTE_STEP = 0.10
DEFAULT_DEMOTE_STEP = 0.10
TOP_HITS_DISPLAY = 10
SORT_CHOICES = ("hits", "confidence", "recent")
EXPORT_FORMATS = ("md", "json")
ID_WIDTH = 8

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$")
_DURATION_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_timestamp(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso(dt: Optional[datetime]) -> str:
    if dt is None:
        return "-"
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_duration(text: str) -> timedelta:
    match = _DURATION_RE.match(text or "")
    if not match:
        raise argparse.ArgumentTypeError(
            "expected a duration such as 30m, 12h, 90d or 2w, got %r" % (text,)
        )
    amount = float(match.group(1))
    unit = match.group(2)
    return timedelta(seconds=amount * _DURATION_SECONDS[unit])


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _fmt_confidence(value: float) -> str:
    return "%.2f" % float(value)


def _fmt_age(reference: datetime, now