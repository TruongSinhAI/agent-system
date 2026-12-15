```python
"""
weekly_insight_digest.py

Weekly insight digest widget.

Renders a single Markdown/HTML report to `reports/digest_YYYY-WW.md` containing:

  1. Volume trend sparkline over 30 days
  2. Quality score distribution with the 5 sub-scores broken out
  3. Top-5 task types by cost, with cost-per-successful-outcome
  4. Newly promoted and newly pruned KB entries, with a diff
  5. Unresolved near-misses, ranked by severity
  6. A generated `## Recommended Actions` section produced by an LLM pass
     over sections 2-5, proposing at most 3 concrete changes

The digest is emitted automatically every Monday 06:00 (local time).
Prior digests are archived under `reports/archive/` so that week-over-week
deltas can be computed against the previous run.

Usage
-----
    from weekly_insight_digest import WeeklyInsightDigest, DigestScheduler

    widget = WeeklyInsightDigest(
        tasks=task_repo,
        quality=quality_repo,
        kb=kb_repo,
        near_misses=nm_repo,
        llm=llm_client,
    )
    path = widget.emit()            # render + archive + write

    DigestScheduler(widget).start() # blocks; fires Mondays 06:00
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import html as _html
import json
import logging
import re
import statistics
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

__all__ = [
    "WeeklyInsightDigest",
    "DigestScheduler",
    "DigestResult",
    "QualityRecord",
    "TaskTypeCost",
    "KBChange",
    "NearMiss",
]

log = logging.getLogger("weekly_insight_digest")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

REPORT_DIR = Path("reports")
ARCHIVE_DIR = REPORT_DIR / "archive"

VOLUME_WINDOW_DAYS = 30
MAX_RECOMMENDED_ACTIONS = 3
SPARKLINE_RAMP = "▁