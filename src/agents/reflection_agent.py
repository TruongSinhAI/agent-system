"""Scheduled reflection agent.

Invoked by cron as::

    python -m src.agents.reflection_agent --window 24h

What it does
------------
1. Loads every task recorded in the last ``--window`` (default ``24h``) and
   clusters them by ``(tool_chain_hash, task_type)``.
2. For every cluster with ``n >= MIN_CLUSTER_SIZE`` (default 5) it asks the LLM
   to identify the dominant step pattern and emits a *candidate playbook*.
3. For every ``task_type`` whose ``retry_rate > 20%`` or whose mean
   ``quality_score < 0.7`` it emits a *friction report* containing the failing
   step and a proposed rule / prompt change.
4. Candidate playbooks are written to ``knowledge_base.db`` with
   ``status='pending_review'``; friction reports are appended to
   ``reports/friction_<YYYY-MM-DD>.md``.

Promotion / rejection of candidates is handled by the knowledge-base CLI::

    python -m src.cli.kb promote <entry_id>   # status -> 'active'
    python -m src.cli.kb reject  <entry_id>   # status -> 'rejected'

The status-transition helpers used by that CLI live in this module
(:func:`promote_entry`, :func:`reject_entry`) so the review workflow and the
agent share one implementation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = Path(os.environ.get("KB_DB_PATH", "knowledge_base.db"))
DEFAULT_REPORTS_DIR = Path(os.environ.get("KB_REPORTS_DIR", "reports"))

MIN_CLUSTER_SIZE = 5            # (2) clusters smaller than this are ignored
RETRY_RATE_THRESHOLD = 0.20     # (3) friction trigger: retry rate
QUALITY_SCORE_THRESHOLD = 0.70  # (3) friction trigger: mean quality