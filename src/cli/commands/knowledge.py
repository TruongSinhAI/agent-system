"""Command-line interface.

Provides the top-level entrypoint and the ``kb`` command group:

    kb search <query>              semantic search over entries
    kb stats                       corpus health / usage statistics
    kb promote <id>                mark an entry as canonical (high trust)
    kb export --format json|md     audit dump of the corpus

The store is resolved through :func:`_resolve_store`, which prefers a
project-provided knowledge-base adapter and falls back to a small
JSON-backed implementation so the CLI stays usable standalone.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

__all__ = ["main", "build_parser"]

DEFAULT_DB_PATH = Path(os.environ.get("KB_DB", "~/.local/share/kb/entries.json")).expanduser()
DEFAULT_TOP_K = 5
DEFAULT_STALE_DAYS = 30
TOP_USAGE = 10
_EXIT_OK = 0
_EXIT_ERROR = 1

_STOPWORDS = frozenset(
    """a an and are as at be but by for from had has have how i if in into is it its of on
    or so that the their then there these they this to was we what when where which who why
    will with you your""".split()
)


# --------------------------------------------------------------------------- #
# Domain model
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    """A single knowledge-base entry."""

    id: str
    text: str
    kind: str = "insight"
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_used_at: datetime | None = None
    use_count: int = 0
    canonical: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "Entry":
        entry_id = str(
            raw.get("id")
            or raw.get("entry_id")
            or raw.get("uuid")
            or raw.get("key")
            or ""
        )
        text = str(
            raw.get("text")
            or raw.get