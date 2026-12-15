```python
"""`knowledge` CLI command group.

Provides four subcommands:

    knowledge search <query> [--k 5]
        Hybrid BM25 + vector retrieval over ``base.jsonl``.

    knowledge add <text> --tags a,b --source <url>
        Insert a manually authored entry.

    knowledge lint
        Flag near-duplicates, contradictions, and entries unused for 90 days.

    knowledge stats
        Entries/day, top tags, retrieval hit-rate, and the number of entries
        that changed an outcome. The result is rendered into the daily summary
        report by ``render_daily_summary``.

`knowledge lint` is also wired into the nightly maintenance job so that
near-duplicate merges and low-hit decay happen without human intervention.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

#: Default number of hits returned by `knowledge search`.
DEFAULT_TOP_K = 5

#: BM25 saturation and length-normalisation constants.
BM25_K1 = 1.5
BM25_B = 0.75

#: Weight of the lexical (BM25) half of the hybrid retrieval score.
LEXICAL_WEIGHT = 0.5

#: Cosine similarity above which two entries are considered near-duplicates.
DUPLICATE_COSINE_THRESHOLD = 0.88

#: Cosine similarity above which two *contradicting* entries are flagged.
CONTRADICTION_COSINE_THRESHOLD = 0.72

#: Entries not hit for this many days are flagged as stale by `knowledge lint`.
STALE_UNUSED_DAYS = 90

#: A contradiction needs this many conflicting cue tokens to be reported.
CONTRADICTION_MIN_CUES = 1

#: Rolling window (days) used for the retrieval hit-rate statistic.
HITRATE_WINDOW_DAYS = 30

#: Traces newer than this are considered "recent" by the curator.
RECENT_TRACE_WINDOW_DAYS = 14

#: Base file that holds the portable knowledge base.
BASE_FILENAME =