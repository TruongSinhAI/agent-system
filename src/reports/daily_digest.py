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
                  [--print-cron]

Data sources (all optional; missing sources degrade to zeroes):
    data/tasks.jsonl        one JSON object per task execution
    data/kb.jsonl           one JSON object per KB entry (seen_count, ...)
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

# --- cron / run log ---------------------------------------------------------
CRON_SCHEDULE = "59 23 * * *"
CRON_COMMAND = "report digest --date today"
DIGEST_RUN_DIR = Path("reports") / "digest"
DIGEST_RUN_LOG = DIGEST_RUN_DIR / ".log"

LATEST_BLOB_PATH = Path("reports") / "digest-latest.json"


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
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def _row_date(row: Dict[str, Any]) -> Optional[date]:
    for key in ("date", "day", "ts", "timestamp", "created_at", "finished_at"):
        raw = row.get(key)
        if not raw:
            continue
        if isinstance(raw, (int, float)):
            try:
                return datetime.fromtimestamp(float(raw), timezone.utc).date()
            except (OverflowError, OSError, ValueError):
                continue
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).date()
        except ValueError:
            continue
    return None


def _pct(part: float, whole: float) -> float:
    return 0.0 if not whole else round(100.0 * part / whole, 1)


def _delta(cur: float, base: float) -> float:
    return round(cur - base, 2)


def _fmt_delta(value: float, suffix: str = "") -> str:
    sign = "+" if value >= 0 else ""
    return f"{sign}{value}{suffix}"


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 2)
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 2)


def _num(row: Dict