```python
"""`kb` -- knowledge-base command group for the agent CLI.

Storage is a single JSON document (default: ``$KB_STORE`` or
``~/.local/share/agent-kb/entries.json``) so the knowledge base is portable,
inspectable and cheap to back up.

The module is intentionally usable in two ways:

1. As a CLI command group::

       kb add refactor --pattern "extract helper before touching {target}" --tags refactor,safety
       kb search "how do I refactor a module" --task-type refactor --limit 3
       kb stats
       kb export --format md --out KB.md

2. As a library, so the planner can pull context before generating a plan::

       from agent_cli.kb import kb_search

       for hit in kb_search("migrate the database schema", task_type="migration", limit=3):
           print(hit.pattern, hit.score)

       context = kb_search("migrate the database schema").as_prompt_context()

Register the group from the main entrypoint::

    from agent_cli.kb import register_kb
    register_kb(subparsers)          # argparse subparsers / click-like group
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from uuid import uuid4

__all__ = [
    "Entry",
    "SearchHit",
    "SearchResults",
    "KnowledgeBase",
    "kb_search",
    "kb_add",
    "kb_stats",
    "kb_export",
    "build_kb_parser",
    "register_kb",
    "main",
]

SCHEMA_VERSION = 1

DEFAULT_STORE = Path(
    os.environ.get("KB_STORE") or (Path.home() / ".local" / "share" / "agent-kb" / "entries.json")
)
DEFAULT_STALE_DAYS = int(os.environ.get("KB_STALE_DAYS", "90"))
DEFAULT_LIMIT = 5
MAX_LIMIT = 200