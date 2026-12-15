```python
"""cli/__main__.py — kb CLI: harvest, distill, promote, stats, prune.

Usage:
    kb harvest --since 7d
    kb distill --since 7d --min-count 3 [--dry-run]
    kb promote <id> --tags prompt,cache
    kb stats [--days 30]
    kb prune --older 90d --unused 0
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("KB_ROOT", Path.cwd()))
TASK_LOG_DIR = ROOT / "logs" / "tasks"
KNOWLEDGE_DIR = ROOT / "knowledge"
DISTILLED_DIR = KNOWLEDGE_DIR / "entries" / "distilled"
RAW_DIR = KNOWLEDGE_DIR / "entries" / "raw"
INDEX_PATH = KNOWLEDGE_DIR / "index.json"
HARVEST_PATH = KNOWLEDGE_DIR / "harvest.json"
RETRIEVAL_LOG = ROOT / "logs" / "retrievals.jsonl"

MIN_CLUSTER_SIZE = 3
DEFAULT_SINCE = "7d"
DEFAULT_OLDER = "90d"
DEFAULT_UNUSED = 0
DEFAULT_GROWTH_DAYS = 30
TOP_RETRIEVED = 10

DURATION_RE = re.compile(r"^\d+(?:\.\d+)?(?:ms|s|m|h|d)$")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def parse_duration(value: str) -> timedelta:
    """Parse '7d', '36h', '500ms', '12m', '3s' into a timedelta."""
    if not DURATION_RE.match(value):
        raise argparse.ArgumentTypeError(
            f"invalid duration {value!r}; expected e.g. 7d, 36h, 500ms, 12m, 3s"
        )
    num, unit = value[:-2], value[-2:]
    amount = float(num)
    return {
        "ms": timedelta(milliseconds=amount),
        "s": timedelta(seconds=amount),
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
    }[unit]


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def prompt_hash(prompt: str) -> str:
    return hashlib.sha1(" ".join(prompt.lower().split()).encode()).hexdigest()[:12]


def read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return default


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def print_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    """Render a fixed-width table; truncates cells to the widest header."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], min(len(cell), 40))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("  ".join("-" * w for w in widths))
   