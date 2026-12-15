"""Knowledge ROI: retrieval telemetry, metrics, dashboard widget, and CLI.

Instrumentation contract
------------------------
Every time a task prompt is assembled, ``KbRetrievalTelemetry.record_injection``
is called -- *including* when zero KB entries matched (an empty ``kb_hits`` list
is a first-class event, otherwise the hit-rate denominator is wrong). Each event
captures the injected entries and their retrieval rank. When the task finishes,
``record_outcome`` stamps whether it completed clean.

All events are appended to ``data/telemetry/kb_retrieval.jsonl`` (one JSON object
per line, append-only, tolerant of malformed legacy lines).

Widget tiles
------------
1. KB coverage          -- % of observed task types with >=1 matching entry
2. Retrieval hit rate   -- % of tasks where >=1 entry was injected
3. Clean-completion delta -- rate WITH injected entries minus rate WITHOUT
4. Top uncovered task types by volume (the KB gaps to fill next)

CLI
---
    kb value --window 30d [--json] [--top 5] [--path PATH]
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths / constants
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parents[2]
KB_RETRIEVAL_LOG = REPO_ROOT / "data" / "telemetry" / "kb_retrieval.jsonl"

DEFAULT_WINDOW = "30d"
TOP_GAP_COUNT = 5
TILE_WIDTH = 40
WIDGET_TITLE = "Knowledge ROI"
DAILY_SUMMARY_PANEL_INDEX = 0  # first panel of the daily summary


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso(value: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
