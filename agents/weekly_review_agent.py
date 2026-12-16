```python
#!/usr/bin/env python3
"""
agents/weekly_report.py — scheduled weekly reporting agent.

Cron: Sunday 06:00  ->  0 6 * * 0

Reads the trailing 7 days of metrics/day-*.jsonl plus knowledge-base stats and
emits a markdown report to reports/weekly-YYYY-MM-DD.md containing:

  1. Task volume trend
  2. Top 5 slowest intent classes
  3. Near-miss count and causes
  4. KB growth and top promoted patterns
  5. Three concrete suggested rule/prompt changes derived from the
     highest-frequency inefficiency

Usage:
    python agents/weekly_report.py                 # generate this week's report
    python agents/weekly_report.py --dry-run       # print plan, touch nothing
    python agents/weekly_report.py --register      # add cron entry to scheduler
    python agents/weekly_report.py --register --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ROOT = Path(os.environ.get("AGENT_ROOT", Path.cwd()))
METRICS_GLOB = "metrics/day-*.jsonl"
KB_DIR = ROOT / "knowledge"
KB_STATS_FILE = KB_DIR / "stats.json"
REPORTS_DIR = ROOT / "reports"
SCHEDULER_CONFIG = ROOT / "scheduler.json"

AGENT_NAME = "weekly-report"
CRON_EXPR = "0 6 * * 0"          # Sunday 06:00
WINDOW_DAYS = 7
TOP_SLOW = 5
TOP_PATTERNS = 5
SUGGESTIONS = 3

# Inefficiency signature -> suggested remediation.  The highest-frequency
# inefficiency observed in the window selects one of these; the rest are
# rendered as concrete rule/prompt edits.
REMEDIATIONS: Dict[str, Dict[str, str]] = {
    "retries": {
        "label": "retry storms on transient tool failures",
        "rule": (
            "Add rule R-RETRY-BACKOFF: on tool_error in {class}, retry at most "
            "twice with 1s/3s backoff, then escalate to the fallback handler "
            "instead of re-issuing the same call."
        ),
        "prompt": (
            "Append to the system prompt: \"If a tool call fails, do not repeat "
            "it verbatim. Summarise the error, try one alternative tool, then "
            "ask for clarification.\""
        ),
    },
    "low_confidence": {
        "label": "low-confidence intent dispatch",
        "rule": (
            "Add rule R-CONF-THRESHOLD: when intent confidence < 0.62 for "
            "{class}, route to disambiguation rather than executing the "
            "default handler."
        ),
        "prompt": (
            "Append to the system prompt: \"When two intents are within 0.15 "
            "confidence, emit exactly one clarifying question listing both.\""
        ),
    },
    "long_context": {
        "label": "over-long context assembly",
        "rule": (
            "Add rule R-CTX-CAP: cap retrieved KB chunks for {class} at 4 and "
            "drop chunks older than 30 days before prompt assembly."
        ),
        "prompt": (
            "Append to the system prompt: \"Use only the top-ranked KB chunk "
            "needed; do not restate retrieved passages in the answer.\""
        ),
    },
    "handoffs": {
        "label": "excessive human handoffs",
        "rule": (
            "Add rule R-HANDOFF-GATE: require a structured failure record "
            "(intent, attempts, last error) before a {class} task may hand off."
        ),
        "prompt": (
            "Append to the system prompt: \"Before handing off, state what was "
            "tried and the exact failing step in one sentence.\""
        ),
    },
    "schema_violations": {
        "label": "output schema violations",
        "rule": (
            "Add rule R-SCHEMA-VALIDATE: validate {class} output against the "
            "registered JSON schema and re-prompt once on violation."
        ),
        "prompt": (
            "Append to the system prompt: \"Emit only JSON matching the given "
            "schema; no prose, no code fences.\""
        ),
    },
}

DEFAULT_REMEDIATION = "retries"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class WeekData:
    days: List[date] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)
    missing_days: List[date] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# IO helpers
# --------------------------------------------------------------------------- #


def read_jsonl(path: Path) -> Iterable[Dict[str, Any]]:
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                print(f"warn: {path}:{lineno} unreadable JSON, skipped", file=sys.stderr)


def resolve_window(today: date, days: int) -> List[date]:
    return [today - timedelta(days=offset) for offset in range(days, 0, -1)]


def load_week(today: date, days: int) -> WeekData:
    data = WeekData(days=resolve_window(today, days))
    wanted = {d.isoformat(): d for d in data.days}
    for path in sorted(ROOT.glob(METRICS_GLOB)):
        stem = path.stem[len("day_"):]
        if stem not in wanted:
            continue
        for event in read_jsonl(path):
            event["_day"] = wanted[stem]
            data.events.append(event)
    present = {e["_day"] for e in data.events}
    data.missing_days = [d for d in data.days if d not in present]
    return data


def load_kb_stats() -> Dict[str, Any]:
    if not KB_STATS_FILE.exists():
        return {"available": False, "patterns": 0, "promoted": 0, "growth": 0}
    try:
        stats = json.loads(KB_STATS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"available": False, "patterns": 0, "promoted": 0, "growth": 0}
    stats["available"] = True
    return stats


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #


def volume_trend(data: WeekData) -> List[Tuple[date, int]]:
    counts = Counter(e["_day"] for e in data.events)
    return [(d, counts.get(d, 0)) for d in data.days]


def slowest_intents(data: WeekData) -> List[Tuple[str, float, int]]:
    buckets: Dict[str, List[float]] = defaultdict(list)
    for e in data.events:
        intent = e.get("intent") or "unknown"
        latency = e.get("latency_ms")
        if isinstance(latency, (int, float)):
            buckets[intent].append(float(latency))
    ranked = [
        (intent, sum(v) / len(v), len(v))
        for