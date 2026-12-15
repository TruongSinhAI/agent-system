```python
"""`QualityTrendWidget` — verification-quality trend panels for the dashboard.

Panels
------
1. ``score_trend``      mean ``verification_score`` over the trailing 30 days,
                        with a 0.6 acceptance threshold line.
2. ``task_volume``      daily task volume with a 7-day moving average, used to
                        surface load shifts that confound score movement.
3. ``kb_health``        knowledge-base health: total entries, the share of tasks
                        that retrieved at least one entry, and mean retrieval
                        similarity.
4. ``worst_task_types`` top-5 task types ranked by lowest mean score, each row
                        deep-linked to a ``kb search`` for that task type.

Panels (1) and (3) are also rendered as a compact summary block on the homepage
via :func:`register`.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from statistics import fmean
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from ..kb import kb_search_url
from ..metrics import metrics_store

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #

SCORE_WINDOW_DAYS = 30
SCORE_THRESHOLD = 0.6
VOLUME_WINDOW_DAYS = 30
VOLUME_MOVING_AVERAGE = 7
WORST_TASK_TYPES = 5

SPARK_WIDTH = 320
SPARK_HEIGHT = 56
SPARK_PAD = 4

__all__ = [
    "QualityTrendWidget",
    "Panel",
    "PanelKey",
    "PanelSet",
    "build_panels",
    "moving_average",
    "register",
]

PanelKey = str
PANEL_SCORE_TREND: PanelKey = "score_trend"
PANEL_TASK_VOLUME: PanelKey = "task_volume"
PANEL_KB_HEALTH: PanelKey = "kb_health"
PANEL_WORST_TASK_TYPES: PanelKey = "worst_task_types"

HOME_PAGE_PANELS: Tuple[PanelKey, ...] = (PANEL_SCORE_TREND, PANEL_KB_HEALTH)


# --------------------------------------------------------------------------- #
# Small value types
# --------------------------------------------------------------------------- #


class SeriesPoint(N