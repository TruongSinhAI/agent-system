Weekly PatternMiner agent.

Clusters the trailing window of successful task traces by *task type* and
*parameter signature*, looks for tool-call orderings that repeat across at
least ``MIN_SEQUENCE_COUNT`` tasks, and emits each repeatable ordering as a
candidate knowledge entry (a "proposal") under ``knowledge/proposals/``.

Every proposal carries a diff-style preview of the markdown that would be
promoted, so a human can review it before it becomes knowledge.  Proposals are
resolved with the knowledge-base CLI::

    kb accept <proposal-id>
    kb reject <proposal-id> --reason "one-off migration, not repeatable"

Rejections are appended to ``knowledge/rejections.jsonl`` and are honoured on
every subsequent run: a signature that has already been rejected is never
re-proposed unless the rejection is removed.

The agent also runs nightly.  Each run clusters the trailing window of
``kb/entries`` and ``metrics/`` by *prompt_hash similarity* and *tool-call
sequence*, then writes the five most recurring task patterns -- with their
average cost and average duration -- to
``kb/entries/_insights/<YYYY-MM-DD>.md``::

    python -m src.agents.pattern_miner mine --window 7d
    python -m src.agents.pattern_miner insights --list
    python -m src.agents.pattern_miner accept prop-foo-bar-1a2b3c4d
    python -m src.agents.pattern_miner reject prop-foo-bar-1a2b3c4d --reason "..."

The three highest-ranked insights are injected into the planning agent's
system prompt as *soft guidance* (see :func:`render_soft_guidance`); they are
advisory hints, never hard constraints, so the planner may still deviate when
the trace argues for it.

On top of that, a **weekly improvement job** reads the ledger and writes
``reports/improvement_proposals_<date>.md``.  It reports:

  1. task types whose ``degraded_rate`` exceeds ``DEGRADED_RATE_THRESHOLD``
  2. ``prompt_hash`` clusters with more than ``PROMPT_CLUSTER_MIN_OCCURRENCES``
     occurrences (candidates for templating)
  3. the tools contributing the most retries and latency
  4. the cost-per-task trend across the window
  5. three ranked proposals, each with a ``type``, a ``target_file`` and an
     ``expected impact``

The same run refreshes the ``dashboard/widgets/health.py`` widget, which
renders success_rate, degraded_rate, p95 latency and cost-per-task
sparklines::

    python -m src.agents.pattern_miner --window 7d
    python -m src.agents.pattern_miner weekly --window 7d

Side effects:
  * writes one markdown proposal per detected pattern under
    ``knowledge/proposals/``
  * writes ``kb/entries/_insights/<date>.md`` with the top
    ``INSIGHTS_TOP_N`` recurring patterns
  * writes ``reports/improvement_proposals_<date>.md`` with the five weekly
    sections and the three ranked proposals
  * refreshes ``dashboard/widgets/health.py`` with the four sparkline series
  * appends a human-readable digest to ``reports/weekly_digest.md``
  * registers/refreshes the nightly (``0 6 * * 1`` weekly roll-up) cron entry
    in the existing scheduler config

Only successful records participate: failures carry no trustworthy
plan_sequence or cost signal and would bias both the modal plan and the
median latency/token figures.  Degraded records are tracked separately, since
they are the signal the weekly job is looking for.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]

RECORDS_PATH = REPO_ROOT / "data" / "task_records.jsonl"
KB_ENTRIES_DIR = REPO_ROOT / "kb" / "entries"
METRICS_PATH = REPO_ROOT / "metrics" / "task_metrics.jsonl"
INSIGHTS_DIR = KB_ENTRIES_DIR / "_insights"
PROPOSALS_DIR = REPO_ROOT / "knowledge" / "proposals"
REJECTIONS_PATH = REPO_ROOT / "knowledge" / "rejections.jsonl"
DIGEST_PATH = REPO_ROOT / "reports" / "weekly_digest.md"
SCHEDULER_CONFIG = REPO_ROOT / "config" / "scheduler.yaml"
REPORTS_DIR = REPO_ROOT / "reports"
HEALTH_WIDGET_PATH = REPO_ROOT / "dashboard" / "widgets" / "health.py"

MIN_SEQUENCE_COUNT = 5
MIN_CLUSTER_COUNT = 10
TOP_INTENTS_IN_DIGEST = 5

# Nightly insight roll-up.
INSIGHTS_TOP_N = 5
SOFT_GUIDANCE_N = 3
PROMPT_SIMILARITY_THRESHOLD = 0.62

# Weekly improvement job.
DEGRADED_RATE_THRESHOLD = 0.15
PROMPT_CLUSTER_MIN_OCCURRENCES = 20
TOP_RETRY_TOOLS = 5
COST_TREND_BUCKETS = 4
IMPROVEMENT_PROPOSALS_N = 3
SPARKLINE_BUCKETS = 12

WINDOW_ALIASES = {
    "1d": timedelta(days=1),
    "7d": timedelta(days=7),
    "14d": timedelta(days=14),
    "30d": timedelta(days=30),
}

DEFAULT_INSIGHT_WINDOW = "7d"
DEFAULT_WEEKLY_WINDOW = "7d"

CRON_EXPRESSION = "0 6 * * 1"
SCHEDULE_JOB_NAME = "pattern_miner.weekly"

PROPOSAL_STATUS_PENDING = "pending"
PROPOSAL_STATUS_ACCEPTED = "accepted"
PROPOSAL_STATUS_REJECTED = "rejected"

SPARK_RAMP = " .:-=+*#%@"


# --------------------------------------------------------------------------
# Window parsing
# --------------------------------------------------------------------------


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as ``7d`` / ``12h`` into a timedelta."""
    spec = (spec or "").strip().lower()
    if spec in WINDOW_ALIASES:
        return WINDOW_ALIASES[spec]
    if len(spec) >= 2 and spec[-1] in "dhmw":
        try:
            amount = int(spec[:-1])
        except ValueError as exc:  # pragma: no cover - defensive
            raise ValueError(f"unparseable window: {spec!r}") from exc
        unit = {"d": "days", "h": "hours", "w": "weeks", "m": "minutes"}[spec[-1]]
        return timedelta(**{unit: amount})
    raise ValueError