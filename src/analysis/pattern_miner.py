```python
"""Weekly batch job: mine reusable prompt patterns from successful task records.

Groups successful task records by the signature ``(task_type, tool_sequence)``,
keeps signatures that occur 10 or more times, and for each surviving signature
emits a ``prompt_tweak`` suggestion proposing a reusable template in which the
shared tool sequence is pre-filled and the variable slots are marked ``{input}``.

Suggestions are written to ``data/suggestions/patterns.json`` and surfaced by
``cli/suggest.py --list`` (this module is importable as that entry point).

The module also hosts the nightly job exposed as
``cli/suggest.py analyze patterns --window 7d``: it clusters completed task
traces by ``(task_type, tool_sequence)``, runs n-gram frequency mining over the
tool sequences, promotes any sequence seen at least ``PROMOTE_MIN_OCCURRENCES``
times with a 100% success rate into a cached template written to
``knowledge/templates.json``, and reports the top ``TOP_N`` templates by volume
together with their average duration and cost. Promoted templates are offered to
the planner through ``planner_fast_path`` as a fast-path branch that skips
re-planning.
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Sequence, Tuple

RECORDS_PATH = os.environ.get("PATTERNS_RECORDS", "data/records/tasks.jsonl")
SUGGESTIONS_PATH = os.environ.get("PATTERNS_SUGGESTIONS", "data/suggestions/patterns.json")
TEMPLATES_PATH = os.environ.get("PATTERNS_TEMPLATES", "knowledge/templates.json")
MIN_OCCURRENCES = 10
PROMOTE_MIN_OCCURRENCES = 20
TOP_N = 10
MAX_NGRAM = 3
WEEK = timedelta(days=7)

Signature = Tuple[str, Tuple[str, ...]]
Gram = Tuple[str, ...]

_WINDOW_UNITS = {
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


# --------------------------------------------------------------------------- #
# record loading
# --------------------------------------------------------------------------- #
def load_records(path: str = RECORDS_PATH) -> List[dict]:
    if not os.path.exists(path):
        return []
    records: List[dict]