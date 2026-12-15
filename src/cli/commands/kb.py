"""Command-line entry point.

Command groups
--------------
``init``    scaffold a new workspace
``run``     execute a task with knowledge-base assistance
``status``  show workspace / index state
``kb``      knowledge-base maintenance and curation:
            ``kb stats``               total entries, entries by category,
                                       reuse_count distribution, avg entries/day,
                                       oldest / newest entry
            ``kb search <query>``      top-5 semantic matches with their recipes
                                       and reuse counts
            ``kb promote --min-reuse 3``  mark high-reuse recipes as "blessed" so
                                       they can be auto-injected into prompts
            ``kb export --format md``  generate a human-readable runbook from the
                                       blessed recipes, e.g.
                                       ``kb export --format md > docs/runbook.md``

Every ``kb`` subcommand accepts ``--json`` so the dashboard can consume the
output programmatically:

    python -m src.cli kb stats --json
    python -m src.cli kb search "flaky http retry"
    python -m src.cli kb promote --min-reuse 3
    python -m src.cli kb export --format md > docs/runbook.md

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
    these those as when while