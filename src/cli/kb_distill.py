"""`kb distill` — mine recent task-execution traces into reusable procedures.

`kb distill` reads the tail of the task-execution trace log, clusters task
records by *prompt signature* (the normalised user prompt) plus the ordered
tool-call sequence used to satisfy it, and surfaces every cluster that recurs
at least ``--min-count`` times (default: 3) as a candidate reusable procedure.

Each candidate is rendered as a draft knowledge-base entry carrying:

* a title derived from the dominant prompt/task type,
* a trigger condition (prompt signature + tool fingerprint + example prompts),
* an ordered step list reconstructed from the successful tool sequence,
* provenance links back to every source ``task_id`` in the cluster.

Drafts are emitted as JSON under ``knowledge_base/candidates/``.  Nothing is
promoted into the live KB (``knowledge_base/entries.json``) unless ``--apply``
is passed; ``--dry-run`` previews the run without writing anything.

    kb distill [--window 7d] [--min-count 3] [--dry-run]
    kb distill --apply [--window 30d] [--min-count 5]
    kb distill --prune [--prune-window 30d]

Every mining run prints a table of
``cluster_id | occurrences | avg_tokens | avg_latency | proposed_entry`` and
persists a ``distilled_at`` watermark so later runs only look at new traces.
``kb distill --prune`` separately flags live KB entries that recorded zero
retrieval hits over the last 30 days.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

# --------------------------------------------------------------------------- #
# Layout / defaults
# --------------------------------------------------------------------------- #

KB_HOME = Path(os.environ.get("KB_HOME", Path.cwd())).resolve()

TRACE_LOG = KB_HOME / "kb" / "state" / "traces" / "traces.jsonl"
RETRIEVAL_LOG = KB_HOME / "kb" / "state" / "re