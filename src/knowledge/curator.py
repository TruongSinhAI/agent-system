"""Nightly knowledge-base curation.

CLI
---
    system kb curate [--now ISO8601] [--dry-run] [--force-digest]
    system kb curate --inject --task "how do I rotate a staging DB credential"

Pipeline (run_curation)
-----------------------
1. cluster    group KB entries by canonical signature (exact signature key,
              then embedding-similarity merge across near-duplicate signatures)
2. promote    entries with success_count >= 3 and confidence >= 0.8 become
              active playbooks in the 'playbooks' index
3. inject     select_playbooks() retrieves <= 3 playbooks by embedding
              similarity to the incoming task and hard-caps prompt injection
              at 3 playbooks / 800 tokens to prevent context bloat
4. archive    entries unused for 30 days are moved to cold storage
5. digest     weekly: top 5 playbooks by usage, top 5 knowledge gaps,
              entries flagged as contradictory
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

__all__ = [
    "KBEntry",
    "KBStore",
    "CurationReport",
    "run_curation",
    "cluster_by_signature",
    "promote_playbooks",
    "archive_stale",
    "detect_contradictions",
    "select_playbooks",
    "inject_into_system_prompt",
    "render_weekly_digest",
    "main",
]

# --------------------------------------------------------------------------- #
# Curation policy                                                             #
# --------------------------------------------------------------------------- #

PROMOTE_SUCCESS_MIN: int = 3
PROMOTE_CONFIDENCE_MIN: float = 0.8

ARCHIVE_IDLE_DAYS: int = 30

INJECT_MAX_PLAYBOOKS: int = 3
INJECT_MAX_TOKENS: int = 800
INJECT_MIN_SIMILARITY: float = 0.35

DIGEST_TOP_N: int = 5
DIGEST_INTERVAL: timedelta