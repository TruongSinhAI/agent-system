"""system health — daily operational digest for the task engine.

Adds a `system health` CLI command that prints a daily digest of:

  * task volume vs. 7-day / 30-day moving averages
  * success rate
  * verification coverage
  * p50 / p95 task duration
  * retry rate
  * tool-error rate
  * knowledge base growth (entries added / retrieved)

`system health --days N` additionally prints a *diagnostic* report — the
report that would have immediately flagged a blind spot such as "100% success
rate with no rework/degraded/silent-failure records, and a knowledge base that
is never retrieved".

Diagnostic sections:

  1. THROUGHPUT      - tasks/day, 7-day trend, p50 / p95 latency
  2. OUTCOME MIX     - SUCCESS / SUCCESS_WITH_REWORK / DEGRADED /
                       SILENT_FAILURE / FAILED counts + percentages, with a
                       hard warning banner when success rate == 100.0% *and*
                       no SILENT_FAILURE / DEGRADED records exist
                       ("Suspiciously perfect: classifier may not be firing")
  3. KNOWLEDGE       - total entries, promoted vs candidate, retrieval rate
                       (tasks with >=1 retrieved entry / total tasks), stale
                       entries
  4. COVERAGE        - top 10 recurring prompt clusters with no matching
                       knowledge entry
  5. RECOMMENDATIONS - auto-generated next actions

Exit code is 1 when any warning fires, so the command can run in CI or cron
and be piped into the daily digest.

Usage:

    python -m system_health health
    python -m system_health health --json
    python -m system_health health --watch --interval 300
    python -m system_health health --date 2024-05-01 --window 30
    python -m system_health health --days 7
    python -m system_health health --days 30 --json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping