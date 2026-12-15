`system insights` — weekly knowledge-base digest command.

Adds a single CLI subcommand to the agent knowledge-base tool:

    kb system insights [options]

It reads the knowledge base (JSONL / JSON task ledger), prints a weekly digest
containing:

  * task volume trend (per-bucket counts + least-squares slope)
  * top 5 task types by volume
  * p50 / p95 / p99 duration per task type
  * success rate split by task_type
  * token + cost per task_type
  * top-10 most repeated normalized prompts with occurrence counts
  * `reuse rate` = tasks that matched an existing knowledge entry / total tasks
  * a `repeated_patterns` section listing task signatures that occurred
    >= 3 times with near-identical inputs

and, with `--suggest-automations`, surfaces candidates whose pattern frequency
exceeds a threshold, writing a generated draft automation spec for each one to
`proposals/automations/`.

Options:

    --window 7d|30d          rolling analysis window (default 7d)
    --group-by task_type|hour|tool
                             bucket key for the volume trend (default task_type)
    --json                   emit the machine-readable payload instead of text

Registration (no-op if the host CLI does not expose `system`):

    from kb_cli.commands import system_insights
    system_insights.register(subparsers.add_parser("system", ...).add_subparsers())

The companion dashboard widget lives in `src/dashboard/widgets/reuse_rate.py`
and consumes `reuse_rate_widget_payload()` below to render reuse rate and p95
latency sparklines plus an "unmatched high-frequency prompts" table.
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
    "reuse_rate_widget_payload",
]

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_WINDOW = timedelta(days=7)
DEFAULT_REPETITION_MIN = 3
DEFAULT_SIMILARITY = 0.90
DEFAULT_AUTOMATION_THRESHOLD = 5
DEFAULT_TOP_N = 5
DEFAULT_UNMATCHED_TOP_N = 10
DEFAULT_PROPOSALS_DIR = Path("proposals/automations")
DEFAULT_KB_GLOBS = ("knowledge_base/*.jsonl", "kb/*.jsonl", "*.kb.jsonl", "knowledge_base/tasks