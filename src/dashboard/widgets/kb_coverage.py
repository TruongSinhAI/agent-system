"""Knowledge Coverage & Retrieval Impact dashboard widget + weekly report job.

This module implements a single dashboard widget composed of four panels and a
weekly scheduled job that emails the measured delta summary.

Panels
------
1. KB growth sparkline
   Entries actually added to the knowledge base per day, annotated with the
   deduplication rate (duplicate candidates rejected / candidates seen).

2. Retrieval hit rate
   Percentage of tasks in which at least one KB entry scored above the
   configured threshold *and* was actually injected into the model context.
   A secondary "injection drop-off" figure surfaces cases where retrieval
   cleared the threshold but nothing reached the prompt.

3. Measured delta
   Median token count and median step count for KB-assisted tasks versus
   non-assisted tasks, compared *within the same intent cluster* so the two
   arms are drawn from comparable work. Reported as a % improvement per
   cluster and as a task-count-weighted overall figure.

4. Coverage leaders and gaps
   Top 10 most-reused KB entries and top 10 zero-coverage intent clusters
   (clusters where no entry cleared the threshold during the window).

Weekly job
----------
``kb_impact_report`` renders the delta summary and emails it to the
configured recipients. Register it with any scheduler that accepts a
name/weekday/hour callable via :func:`register_kb_impact_jobs`.

The store layer is deliberately narrow (see :class:`KBImpactStore`) so the
widget can be pointed at the production warehouse (``SqlKBImpactStore``) or
at an in-memory fixture (``InMemoryKBImpactStore``) during tests.
"""

from __future__ import annotations

import logging
import smtplib
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Iterable, Mapping, Protocol, Sequence

__all__ = [
    "KBImpactConfig",
    "KBImpactStore",
    "SqlKBImpactStore",
    "InMemoryKBImpactStore",
    "KBImpactDashboard",
    "DailyGrowthPoint",
    "HitRateSummary",
    "DeltaSummary",
    "ClusterDelta",
    "EntryReuse",
    "IntentClusterCoverage",
    "kb_impact_report",
    "register_kb_impact_jobs",
    "KnowledgeCoverageWidget",
    "KnowledgeCoverageStore",
    "InMemoryKnowledgeCoverageStore",
    "CoverageRatio",
    "UnansweredQuestion",
    "ReuseROI",
    "register_knowledge_coverage_widget",
]

log = logging.getLogger(__name__)

_SPARK_BLOCKS = " ▁▂▃▄▅▆▇█"


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class KBImpactConfig:
    """Tunables for the widget and the weekly report."""

    #: Minimum retrieval score required for an entry to count as a "hit".
    score_threshold: float = 0.72
    #: Rolling window used by panels 1-3.
    window_days: int = 28
    #: Clusters below this many tasks in either arm are excluded from deltas.
    min_tasks_per_arm: int = 5
    #: Minimum clusters that must contribute before an overall delta is shown.
    min_clusters_for_overall: int = 3
    #: How many entries / clusters the coverage panels list.
    coverage_limit: int = 10
    #: Recipients of the weekly email.
    recipients: Sequence[str] = ()
    sender: str = "kb-impact@noreply.internal"
    subject_prefix: str = "[KB Impact]"
    #: SMTP relay; when unset the email is logged instead of sent.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None


# --------------------------------------------------------------------------
# Knowledge Coverage widget
# --------------------------------------------------------------------------
#
# A second dashboard widget, rendered under the "Learning" section of
# src/dashboard/registry.py. It answers three questions that the impact
# widget above only touches indirectly:
#
#   1. What share of today's tasks were answered from the KB at all?
#   2. Which task_types are asking the most questions we cannot answer?
#   3. What is the KB worth, in tokens, once it has been reused?


@dataclass(frozen=True)
class CoverageRatio:
    """Panel 1: today's covered-vs-uncovered task split, plus the 7-day trend."""

    covered: int
    uncovered: int
    #: covered / (covered + uncovered), 0.0 when no tasks ran.
    ratio: float
    #: One value per day, oldest first, last entry is today.
    trend: Sequence[float] = field(default_factory=tuple)

    def sparkline(self) -> str:
        if not self.trend:
            return ""
        lo, hi = min(self.trend), max(self.trend)
        span = hi - lo
        return "".join(
            _SPARK_BLOCKS[0] if span == 0 else _SPARK_BLOCKS[1 + int(7 * (v - lo) / span)]
            for v in self.trend
        )

    def render(self) -> str:
        if self.covered + self.uncovered == 0:
            return "Coverage: no tasks executed today"
        return (
            f"Coverage: {self.ratio:.1%} of today's tasks matched a KB entry "
            f"({self.covered} covered / {self.uncovered} uncovered) "
            f"{self.sparkline()}"
        )


@dataclass(frozen=True)
class UnansweredQuestion:
    """Panel 2 row: a task_type with volume and no KB entry behind it."""

    task_type: str
    volume: int
    #: Trace id of the most recent occurrence; the row's click target.
    latest_trace_id: str

    def promote_command(self) -> str:
        """Command executed when the row is clicked."""
        return f"kb promote {self.latest_trace_id}"

    def render(self) -> str:
        return f"{self.task_type}: {self.volume} tasks → [{self.promote_command()}]"


@dataclass(frozen=True)
class ReuseROI:
    """Panel 3: KB value expressed in the same units as cost (tokens)."""

    #: sum over reused entries of (avg_procedure_tokens - 0).
    tokens_saved: int
    reused_entries: int
    #: tokens_saved divided by the tokens spent writing those entries.
    roi: float

    def render(self) -> str:
        return (
            f"Reuse ROI: {self.tokens_saved:,} tokens saved across "
            f"{self.reused_entries