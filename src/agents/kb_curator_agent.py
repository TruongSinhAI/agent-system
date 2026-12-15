"""kb.curator — scheduled knowledge-base curation agent.

The `kb-curator` agent runs nightly and keeps `knowledge/` honest.  It performs
four jobs:

1. **Cluster** knowledge entries by ``task_type`` and by *input signature*
   (a normalised, hashable fingerprint of the request that produced the entry).
2. **Promote** clusters that have accumulated ``>= MIN_CLUSTER_SIZE``
   observations into ``knowledge/playbooks/<task_type>.md`` — canonical,
   recommended procedures that agents should reach for first.
3. **Demote / archive** entries whose recent quality score has fallen below
   ``QUALITY_THRESHOLD`` so stale guidance stops being retrieved.
4. **Report gaps** in ``knowledge/gap_report.md``: high-frequency task types
   that still have no playbook, plus repeated near-duplicate inputs that are
   good candidates for templatization.

Registration
------------
* CLI: ``kb-cli curate --dry-run`` (inspection only, nothing is written).
* Cron: ``30 2 * * * kb-cli curate`` — see :func:`cron_line`.

Typical wiring in the CLI entry point::

    from kb import curator
    curator.register(subparsers)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

AGENT_NAME = "kb-curator"
AGENT_VERSION = "1.0.0"

#: nightly, 02:30 local time
CRON_SCHEDULE = "30 2 * * *"
CRON_COMMAND = "kb-cli curate"

KNOWLEDGE_SUBDIR = "knowledge"
PLAYBOOK_SUBDIR = "playbooks"
ARCHIVE_SUBDIR = "archive"
GAP_REPORT_NAME = "gap_report.md"
ENTRIES_NAME = "entries.jsonl"
STATE_NAME = ".curator_state.json"

#: observations required before a cluster is promoted to a playbook
MIN_CLUSTER_SIZE = 3