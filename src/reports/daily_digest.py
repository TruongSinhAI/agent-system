#!/usr/bin/env python3
"""
report digest — daily one-page digest command + dashboard widget.

Sections rendered:
  1. Task volume + 7-day rolling trend (delta vs. rolling average)
  2. Verified vs. unverified success split (outcome-verifier confidence)
  3. Task duration p50 / p95
  4. Top-N task types by volume (default 5) with per-type success rate
  5. Retry and self-correction counts
  6. KB delta: entries added today + retrievals served
  7. Anomalies: suspiciously perfect metrics, silent-failure spikes,
     and a KB that grew 0 entries for N consecutive days

Daily digest file (reports/digest-YYYY-MM-DD.md) additionally contains:
  * task volume and success-rate trend vs. the 7-day average
  * mean / median quality score with delta vs. the 7-day average
  * top 5 near-miss task types (high retries, low quality, partial success)
  * KB entries added today + top 3 most-retrieved patterns
  * a "compounding index" = (entries applied today / total tasks today)

`report digest --date today` renders a four-section markdown digest:
  1. Volume & health — tasks, success rate, near-miss rate, p50/p95 latency,
     retry count
  2. Top task signatures by frequency with avg latency and tokens, flagging
     any signature whose latency rose >25% week-over-week
  3. KB delta — entries added, entries hit, top-5 most-hit entries, and the
     top-5 uncovered signatures (high frequency, no matching KB entry)
  4. Recommended actions auto-derived from the above (e.g. 'signature X ran
     84 times with no KB entry — candidate for kb add')

Schedule via cron (`59 23 * * *`, see --print-cron) and write to
reports/digest-YYYY-MM-DD.md.

The digest is scheduled via cron at 23:59 (`59 23 * * *`, see --print-cron)
and every run appends one line to reports/digest/.log.

`report digest --date today` also renders the daily operations report to
reports/YYYY-MM-DD.md (note: reports/, not reports/digests/) containing:
  * task volume with a 7-day trend sparkline
  * latency and cost axes (p50/p95 latency, cost per task, total cost)
  * top 10 task signatures by volume
  * cache-hit rate derived from promoted templates
  * canary streak (consecutive canary runs with no regression)
  * KB growth: entries added / entries updated
  * a "what changed" diff against yesterday's report
Every run appends a one-line summary to reports/history.log so trend
queries can grep a single flat file.

`report digest` also emits a daily markdown summary covering:
  * tasks completed
  * p95 latency with a 7-day trend arrow (▲ / ▼ / →)
  * token spend (total, plus per-task mean)
  * top 3 most-reused KB entries by seen_count
  * a `new_capabilities` section listing KB entries added that day
Pass `--schedule` to append the rendered summary to a rolling
reports/digest.log, and the last three days are surfaced inline as a
compact table for terminal viewing.

Outputs Markdown to stdout, optional JSON (--json), and auto-appends to
reports/digests/YYYY-MM-DD.md unless --no-write is passed. The machine
readable blob is always mirrored to reports/digest-latest.json so the
dashboard widget can read it without re-running the generator.

Exit status:
    0  digest rendered, no anomalies
    1  one or more anomalies fired (CI/cron should treat this as a warning)
    2  fatal error (bad --date, unreadable source, ...)

Usage:
    report digest [--date today|YYYY-MM-DD] [--json] [--no-write] [--out PATH]
                  [--top N] [--rolling N] [--quiet] [--allow-anomalies]
                  [--print-cron] [--schedule]

Data sources (all optional; missing sources degrade to zeroes):
    data/tasks.jsonl        one JSON object per task execution
    data/kb.jsonl           one JSON object per KB entry (seen_count, ...)
    data/templates.jsonl    promoted templates (cache-hit accounting)
    data/canary.jsonl       canary run results (streak accounting)
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

SCHEMA_VERSION = "1.0"
DIGEST_DIR = Path("reports") / "digests"
APPEND_MARKER = "<!-- report-digest:auto-append -->"

TASKS_PATH = Path("data") / "tasks.jsonl"
KB_PATH = Path("data") / "kb.jsonl"
TEMPLATES_PATH = Path("data") / "templates.jsonl"
CANARY_PATH = Path("data") / "canary.jsonl"

DEFAULT_TOP_N = 5
DEFAULT_ROLLING_DAYS = 7

# --- anomaly thresholds -----------------------------------------------------
PERFECT_SUCCESS_MIN_TASKS = 20
SILENT_FAILURE_RATE = 0.35
KB_STALL_DAYS = 3

# --- daily digest thresholds -------------------------------------------------
NEAR_MISS_TOP_N = 5
NEAR_MISS_RETRY_MIN = 2
NEAR_MISS_QUALITY_MAX = 0.6
TOP_PATTERNS_N = 3

# --- alert thresholds -------------------------------------------------------
SUCCESS_RATE_FLOOR = 98.0
P95_BASELINE_MULT = 1.5
KB_HIT_RATE_FLOOR = 40.0
KB_HIT_RATE_STREAK = 2

# --- digest section thresholds ----------------------------------------------
WEEK_DAYS = 7
SIGNATURE_TOP_N = 5
LATENCY_RISE_PCT = 25.0
UNCOVERED_MIN_RUNS = 10
UNCOVERED_TOP_N = 5
KB_TOP_HITS_N = 5

# --- daily operations report (reports/YYYY-MM-DD.md) ------------------------
DAILY_REPORT_DIR = Path("reports")
DAILY_SIGNATURE_TOP_N = 10
SPARKLINE_DAYS = 7
SPARKLINE_RAMP = " .:-=+*#%"
HISTORY_LOG = DAILY_REPORT_DIR / "history.log"
CANARY_STREAK_FLOOR = 3

# --- cron / run log ---------------------------------------------------------
CRON_SCHEDULE = "55 23 * * *"
CRON_COMMAND = "report digest --date today"
DIGEST_RUN_DIR = Path("reports") / "digest"
DIGEST_RUN_LOG = DIGEST_RUN_DIR / ".log"

LATEST_BLOB_PATH = Path("reports") / "digest-latest.json"

# --- daily summary (tasks / p95 / tokens / KB reuse / new capabilities) -----
SUMMARY_P95_TREND_DAYS = 7
SUMMARY_P95_TREND_PCT = 5.0
TOP_KB_REUSED_N = 3
SUMMARY_LOG = Path("reports") / "digest.log"
SUMMARY_INLINE_DAYS = 3


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_date(value: Optional[str]) -> date:
    if value is None or value.strip().lower() in {"", "today"}:
        return _now().date()
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:  # pragma: no cover - defensive
        raise SystemExit(f"bad --date {value!r}: {exc}")


def _read_jsonl(path: Path) -> List[Dict[str, Any]]: