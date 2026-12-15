```python
#!/usr/bin/env python3
"""
kb -- knowledge-base CLI.

Commands
--------
  kb harvest [--dry-run] [-n N] [--min-successes K] [--since DAYS]
             [--quality-threshold F] [--quiet] [--install-cron]
  kb approve <id> [<id> ...]
  kb reject  <id> [<id> ...]
  kb list [--status candidate|live|rejected]
  kb show <id>

`kb harvest` walks the last N completed tasks (default N=200), clusters them by
task-type signature (normalized prompt template + tool sequence), and for every
cluster with >= 3 successes writes a candidate knowledge entry:

    {task_signature, winning_tool_sequence, avg_quality_score, avg_latency,
     example_inputs, example_outputs, created_from: 'auto-harvest'}

Candidates land in `knowledge/candidates.yaml` and stay inert until a human runs
`kb approve <id>`, which promotes them into the live knowledge base
(`knowledge/knowledge.yaml`).

`kb harvest --dry-run` prints the clusters/candidates that would be written and
touches nothing on disk.

Nightly cron entry (installed with `kb harvest --install-cron`, or paste by hand):

    # kb knowledge harvest -- nightly, 03:15 local
    15 3 * * * cd /srv/agent && /usr/bin/env python3 tools/kb.py harvest --quiet >> var/log/kb-harvest.log 2>&1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# paths & defaults
# --------------------------------------------------------------------------- #

ROOT = Path(os.environ.get("KB_ROOT", Path.cwd()))
TASKS_PATH = ROOT / "tasks" / "completed.yaml"
CANDIDATES_PATH = ROOT / "knowledge" / "candidates.yaml"
KNOWLEDGE_PATH = ROOT / "knowledge" / "knowledge.yaml"
STATE_PATH = ROOT / "knowledge" / ".harvest-state.json"

DEFAULT_HARVEST_LIMIT = 20