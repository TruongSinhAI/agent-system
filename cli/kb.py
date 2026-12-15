"""kb.py — Knowledge Base CLI and Task Planner Integration

Provides a `kb` command group for managing a local knowledge base with hybrid
BM25 + embedding retrieval, plus wiring into the task planner.

CLI surface:

    kb distill --since 7d --min-confidence 0.7
                                 replays recent task traces, groups them by
                                 task_signature, and emits candidate entries
                                 from clusters that succeeded >=3 times with
                                 identical tool sequences; prints a diff-style
                                 preview before anything is written
    kb add --text "..." --tags a,b
                                 manual seeding of a single entry
    kb stats                     entry count, growth over 7/30 days, top 10
                                 signatures by hit_count, and average duration
                                 per category
    kb search "<query>" [--top-k N]
                                 semantic or BM25 lookup returning matching
                                 signatures plus the winning approach for each
    kb add --from-task <task_id> [--note TEXT]
                                 manually promote a finished task into the KB
    kb promote --signature <hash> --threshold 0.8
                                 graduate an entry from 'observed' to
                                 'verified pattern' once hit_count>=5 and
                                 fail_count==0
    kb prune --confidence-below 0.4
                                 decays or removes entries whose last 10 uses
                                 failed
    kb decay --older-than 90d    archives stale entries that have not been hit

`kb distill` is also registered as the daily scheduled job so distillation
happens automatically without operator intervention.

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints), so the surface is reachable as
`agent kb <subcommand>`.
"""

import argparse
import difflib
import hashlib
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")

STOPWORDS = fro