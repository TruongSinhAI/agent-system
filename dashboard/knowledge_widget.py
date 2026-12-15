"""Knowledge base observability: Prometheus gauges + "Knowledge Growth" dashboard widget.

This module is the single source of truth for knowledge-base retrieval
effectiveness metrics.  It exposes three gauges:

    kb_entries_total   gauge  total knowledge-base entries currently stored
    kb_hits_total      gauge  cumulative retrieval hits served
    kb_hit_rate        gauge  hits per stored entry (retrieval effectiveness)

and renders the "Knowledge Growth" dashboard widget containing:

    * total entries
    * entries added in the last 7 days
    * top-10 entries by hit_count
    * stale entries (never retrieved in the last 30 days)
    * a sparkline of cumulative entries over time

`prometheus_client` is optional: when it is unavailable a tiny no-op
shim with the same surface is used so the module still imports and the
widget still renders.
"""

from __future__ import annotations

import html as _html
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "KB_ENTRIES_TOTAL",
    "KB_HITS_TOTAL",
    "KB_HIT_RATE",
    "KnowledgeGrowthStats",
    "compute_growth_stats",
    "cumulative_series",
    "sparkline",
    "render_widget",
    "render_widget_markdown",
    "publish_gauges",
    "observe",
]

TOP_N = 10
RECENT_WINDOW_DAYS = 7
STALE_WINDOW_DAYS = 30
SPARKLINE_WIDTH = 40

_SPARK_BLOCKS = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"


# --------------------------------------------------------------------------
# Prometheus gauges
# --------------------------------------------------------------------------
try:  # pragma: no cover - depends on optional dependency
    from prometheus_client import Gauge  # type: ignore
except Exception:  # pragma: no cover

    class _NoopGauge:  # type: ignore[no-redef]
        """Minimal stand-in for ``prometheus_client.Gauge``."""

        def __