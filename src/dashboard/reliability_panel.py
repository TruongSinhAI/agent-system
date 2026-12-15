"""Weekly knowledge-base scorecard generator.

Entry point
-----------
    python -m src.cli.scorecard --week last
    python -m src.cli.scorecard --week 2025-W07 --notify slack --cron '0 7 * * 1'

Produces ``reports/scorecard-YYYY-WW.md`` containing six widgets:

1. Throughput & class mix (stacked bars + 28-day trend)
2. Latency percentiles per task class vs. SLO
3. Verdict breakdown (SUCCESS / PARTIAL / FAILED) + partial-rate trend line
4. Knowledge coverage (% of task classes with >= 1 validated playbook)
5. Top-5 highest-volume task classes lacking a playbook (the backlog)
6. ``kb-canary`` result: 3 synthetic probe tasks/day, alert on probe failure
   detected within 15 minutes.

The module is dependency-free (stdlib only) so it can run inside the CI
container and from cron without a virtualenv.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ISO_WEEK_RE = re.compile(r"^(?P<year>\d{4})-W(?P<week>\d{1,2})$")
CRON_FIELD_COUNT = 5

DEFAULT_SLO_MS = 1500
SLO_OVERRIDES_MS: Dict[str, int] = {
    "kb.read": 250,
    "kb.write": 900,
    "task.plan": 2000,
    "task.execute": 5000,
}

TREND_DAYS = 28
CANARY_PROBES_PER_DAY = 3
CANARY_ALERT_WINDOW_MINUTES = 15
BLOCK_GLYPHS = " \u2581\u2582\u2583\u2588"
SPARK_GLYPHS = " \u25