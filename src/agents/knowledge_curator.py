```python
"""KnowledgeCurator agent.

Runs nightly, reads the day's task ledger, clusters tasks by
``prompt_hash`` prefix + tool-call signature, and for every cluster with at
least ``MIN_CLUSTER_OCCURRENCES`` (default 5) occurrences drafts a reusable
knowledge entry:

    title
    trigger_conditions
    procedure
    verification

Drafts are written as YAML into ``data/knowledge/pending/`` and stay in
``status: pending`` until either

  * a human approves them (``KnowledgeCurator.approve``), or
  * the rule-based validator (``RuleBasedValidator``) accepts them,

at which point the file is moved to ``data/knowledge/approved/``, flipped to
``status: approved``, and becomes retrievable via ``KnowledgeCurator.retrieve``.

CLI:
    python -m agents.knowledge_curator nightly [--day 2024-05-11]
    python -m agents.knowledge_curator validate
    python -m agents.knowledge_curator approve <entry_id> [--by alice]
    python -m agents.knowledge_curator reject  <entry_id> [--by alice] [--reason ...]
    python -m agents.knowledge_curator search "restart the api" --tools restart_api,health_check
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

try:  # PyYAML is preferred; a minimal emitter/parser keeps the agent usable without it.
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

MIN_CLUSTER_OCCURRENCES = 5          # clusters smaller than this are not drafted
PROMPT_PREFIX_LEN = 8                # characters of prompt_hash used as cluster key
MIN_SUCCESS_RATE = 0.6               # validator gate for auto-approval
MIN_AUTO_CONFIDENCE = 0.5            # validator gate for auto-approval
DUPLICATE_TITLE_JACCARD = 0.80       # near-duplicate suppression vs. approved entries

