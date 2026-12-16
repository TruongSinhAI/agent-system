"""system/learn.py — nightly knowledge generalization job + `system learn` CLI.

Nightly schedule (pick one):

  cron:
    17 3 * * *  cd /app && ./system learn --window 7d >> var/log/learn.log 2>&1

  systemd timer (system/learn.timer):
    [Unit]
    Description=Nightly knowledge generalization
    [Timer]
    OnCalendar=*-*-* 03:17:00
    Persistent=true
    [Install]
    WantedBy=timers.target
  # and system/learn.service -> ExecStart=/app/system learn --window 7d

Behaviour:
  1. read knowledge/entries.jsonl, restrict to the requested window,
     group entries by task_signature.
  2. signatures with n >= 3 and 100% success  -> candidate generalized rule
     written to knowledge/candidates/<slug>.yaml as
     {rule, evidence: [ids], confidence: min(0.95, 0.5 + n/20)}.
  3. signatures with mixed outcomes -> candidate of kind 'decision_boundary'
     naming the parameter that differs between the successful and failed runs.
  4. a candidate is promoted into knowledge/rules.yaml only after two
     consecutive clean windows (clean_windows >= 2).
  5. the run prints a unified diff of the proposed promotions; a human
     approves them with `system learn --promote`.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("SYSTEM_ROOT", Path(__file__).resolve().parent.parent))
ENTRIES = ROOT / "knowledge" / "entries.jsonl"
CANDIDATES_DIR = ROOT / "knowledge" / "candidates"
RULES = ROOT / "knowledge" / "rules.yaml"

MIN_N = 3
CONFIDENCE_FLOOR = 0.5
CONFIDENCE_CAP = 0.95
CLEAN_WINDOWS_REQUIRED = 2
DEFAULT_WINDOW = "7d"

SUCCESS_OUTCOMES = {"success", "ok", "pass", "true", "1"}
FAILURE_OUTCOMES = {"failure", "fail", "error", "false", "0"}


# --------------------------------------------------------------------------- #
# window parsing
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    m = re.fullmatch(r"\s*(\d+)\s*([mhdw])\s*", spec, re.IGNORECASE)
    if not m:
        raise SystemExit(f"system learn: bad window {spec!r} (use e.g. 7d, 24h, 30m, 2w)")
    n, unit = int(m.group(1)), m.group(2).lower()
    return timedelta(**{"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[unit] * 0
                     or {}, **{unit: n}) if False else timedelta(
        minutes=n if unit == "m" else 0,
        hours=n if unit == "h" else 0,
        days=n if unit == "d" else 0,
        weeks=n if unit == "w" else 0,
    )


# --------------------------------------------------------------------------- #
# entry loading
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    id: str
    ts: datetime
    task_signature: str
    outcome: str
    params: Dict[str, object] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


def _parse_ts(value: object) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    s = str(value).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise SystemExit(f"system learn: unparseable timestamp {value!r} in {ENTRIES}")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_entries(since: datetime) -> List[Entry]:
    if not ENTRIES.exists():
        return []
    out: List[Entry] = []
    with ENTRIES.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"system learn: skipping {ENTRIES}:{lineno}: {exc}", file=sys.stderr)
                continue
            ts = _parse_ts(rec.get("ts") or rec.get("timestamp") or rec.get("at"))
            if ts < since:
                continue
            sig = rec.get("task_signature") or rec.get("signature")
            if not sig:
                continue
            outcome = str(rec.get("outcome") or rec.get("result") or "").strip().lower()
            out.append(
                Entry(
                    id=str(rec.get("id") or f"{sig}#{lineno}"),
                    ts=ts,
                    task_signature=str(sig),
                    outcome=outcome,
                    params=rec.get("params") or rec.get("parameters") or {},
                    raw=rec,
                )
            )
    return out


def is_success(outcome: str) -> bool:
    return outcome in SUCCESS_OUTCOMES


def is_failure(outcome: str) -> bool:
    return outcome in FAILURE