```python
"""
anomaly_watch.py

Dashboard widget: "Anomaly Watch"

Surfaces risk signals that a plain success-rate metric hides:
  1. p95 task duration vs 7-day baseline (per task class)
  2. Retry counts per task class
  3. Fast-fail signature: tasks completing in < 1% of median duration
  4. Output-size outliers (robust z-score / MAD)
  5. Rolling window of consecutive `unverifiable` results (default: 3 tasks)

Renders as a red / amber / green strip intended to sit directly above the
success-rate tile on the dashboard.

Usage (dashboard integration):

    from anomaly_watch import AnomalyWatchConfig, AnomalyWatchWidget

    widget = AnomalyWatchWidget(AnomalyWatchConfig())
    strip_html = widget.render(runs)          # HTML fragment
    tile_html  = success_rate_tile.render(runs)

    dashboard.insert_above(success_rate_tile, strip_html)

Or with a custom threshold:

    widget = AnomalyWatchWidget(
        AnomalyWatchConfig(
            p95_ratio_threshold=1.30,     # flag at +30% over baseline
            retry_threshold=1,            # flag at >1 retry
            consecutive_unverifiable=2,   # tighter rolling window
        )
    )
"""

from __future__ import annotations

import html
import math
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class AnomalyWatchConfig:
    """Thresholds for the Anomaly Watch widget.

    Defaults flag when p95 duration rises > 40% over the 7-day baseline,
    or when retries exceed 2 on any task class.
    """

    # --- p95 duration vs baseline ---------------------------------------- #
    p95_ratio_threshold: float = 1.40   # > 1.40 == > 40% above baseline -> RED
    p95_ratio_amber: float = 1.20       #