```python
#!/usr/bin/env python3
"""
agentctl dashboard — operator-facing observability for the agent control plane.

Panels
------
1. Volume & Trend        7d/30d task counts, sparkline, success/degraded/failed stacked bar
2. Quality Distribution  histogram of quality_score, p05/p50/p95, unmeasurable-task counter
3. Knowledge Loop        KB entry count, 7d delta, retrieval coverage %, top uncovered signatures
4. Anomaly Watch         degraded-rate spikes, elevated tool retry rates, empty-output tasks

Usage
-----
    agentctl dashboard                      # rich TUI, 30d window
    agentctl dashboard --range 7d           # rich TUI, 7d window
    agentctl dashboard --json               # machine-readable snapshot on stdout
    agentctl dashboard --watch 60           # live polling every 60s (TUI or JSON lines)
    agentctl dashboard --demo               # synthetic data, no database required

Exit codes
----------
    0  no anomaly rule fired
    1  at least one anomaly rule fired  (safe for cron / CI gating)
    2  usage or data-source error
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Optional rich dependency (plain-text fallback keeps agentctl usable in CI).
# --------------------------------------------------------------------------- #

try:  # pragma: no cover - import guard
    from rich import box
    from rich.console import Console, Group
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    HAS_RICH = True
except Exception:  # pragma: no cover
    HAS_RICH = False

    class _Stub:  # minimal stand-ins so the module imports cleanly
        def __init__(self, *a: object, **k: object) -> None:
            pass

        def __call__(self, *a: object, **k: object) -> "_Stub":
            return self

        def __getattr__(self, name: str) -> "_Stub":
            return