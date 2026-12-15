"""`system insights` — weekly knowledge-base digest command.

Adds a single CLI subcommand to the agent knowledge-base tool:

    kb system insights [options]

It reads the knowledge base (JSONL / JSON task ledger), prints a weekly digest
containing:

  * top 5 task types by volume
  * median and p95 duration per task type
  * token cost per successful task
  * soft-failure rate trend (per-bucket rate + least-squares slope)
  * a `repeated_patterns` section listing task signatures that occurred
    >= 3 times with near-identical inputs

and, with `--suggest-automations`, surfaces candidates whose pattern frequency
exceeds a threshold, writing a generated draft automation spec for each one to
`proposals/automations/`.

Registration (no-op if the host CLI does not expose `system`):

    from kb_cli.commands import system_insights
    system_insights.register(subparsers.add_parser("system", ...).add_subparsers())
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "build_parser",
    "cmd_insights",
    "register",
    "compute_insights",
    "render_digest",
]

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_WINDOW = timedelta(days=7)
DEFAULT_REPETITION_MIN = 3
DEFAULT_SIMILARITY = 0.90
DEFAULT_AUTOMATION_THRESHOLD = 5
DEFAULT_TOP_N = 5
DEFAULT_PROPOSALS_DIR = Path("proposals/automations")
DEFAULT_KB_GLOBS = ("knowledge_base/*.jsonl", "kb/*.jsonl", "*.kb.jsonl", "knowledge_base/tasks.json")
SUCCESS_STATUSES = frozenset({"success", "succeeded", "ok", "completed"})
SOFT_FAILURE_STATUSES = frozenset({"soft_failure", "soft_fail", "degraded", "retried", "partial"})
HARD_FAILURE_STATUSES = frozenset({"failure", "failed", "error