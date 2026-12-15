"""Command-line entry point.

Command groups
--------------
``init``    scaffold a new workspace
``run``     execute a task with knowledge-base assistance
``status``  show workspace / index state
``kb``      knowledge-base maintenance:
            ``kb stats``            entry count, growth rate, top tags, staleness
            ``kb search <query>``   matching rules with usage counts
            ``kb lint``             duplicate / contradictory / low-confidence entries
            ``kb distill --since``  cluster recent entries and promote recurring
                                    patterns into high-confidence rules

The ``kb`` group is registered in :func:`build_parser` alongside the existing
command groups via :func:`register_kb_commands`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import textwrap
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

__all__ = ["build_parser", "main", "register_kb_commands"]

DEFAULT_KB_PATH = Path(os.environ.get("KB_HOME", Path.home() / ".local" / "share" / "kb")) / "rules.jsonl"
EMBEDDING_DIM = 256
_STOPWORDS = frozenset(
    """a an the and or but if then else of for to in on at by with without from into
    is are was were be been being do does did doing have has had it its this that
    these those as when while not no yes should would could will can may might must""".split()
)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class KbEntry:
    """A single knowledge-base rule / observation."""

    id: str
    text: str
    tags: List[str] = field(default_factory=list)
    confidence: float = 0.5
    usage_count: int = 0
    created_at: str = ""
    updated_at: str = ""
    archived: bool = False
    archived_at: Optional[str] = None
    distilled_from: List[str] = field(default_factory=list)

    #