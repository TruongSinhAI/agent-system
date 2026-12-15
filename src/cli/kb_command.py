```python
#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with four actions:

  kb bootstrap --last N     backfill playbooks from historical successful traces
  kb list --type TASK_TYPE  list playbooks for a task type
  kb recall --query TEXT    top-3 matching playbooks with confidence scores
  kb stats                  entry count, coverage by task_type, staleness

``stats``/``bootstrap`` also render a coverage table so an operator can see at a
glance which task types still have no playbook.

The module is intentionally dependency-free (stdlib only) and exposes:

  * ``build_parser()``            -> standalone argparse parser
  * ``register_kb_command()``     -> attach the group to an existing argparse tree
  * ``main()``                    -> console entry point (``python -m kb_cli``)

An optional thin click wrapper is provided in ``build_click_group()`` for
codebases whose main entrypoint uses click instead of argparse.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = os.environ.get(
    "KB_PATH", str(Path.home() / ".local" / "share" / "kb" / "playbooks.db")
)
DEFAULT_TRACES_PATH = os.environ.get(
    "KB_TRACES_PATH", str(Path.home() / ".local" / "share" / "kb" / "traces.jsonl")
)

DEFAULT_BOOTSTRAP_LAST = 500
RECALL_TOP_K = 3

# A trace is considered a "successful" one when its status/outcome matches.
SUCCESS_STATUSES = {
    "success", "succeeded", "successful", "ok", "completed", "complete",
    "done", "resolved", "pass", "passed", "true", "1",
}
FAILURE_STATUSES = {
    "failure", "failed", "error", "