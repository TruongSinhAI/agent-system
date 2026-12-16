"""Dashboard widget: KnowledgeCoverageWidget.

Renders knowledge-base coverage metrics on the operations dashboard in three
panels:

1. Coverage ratio — distinct task signatures with >=1 knowledge entry divided
   by the total distinct signatures seen in the last 30 days, with a target
   line at 0.8.
2. A bar chart of the top 10 task signatures by volume, split into covered vs
   uncovered segments.
3. A "retrieval hit rate" sparkline showing the % of tasks where
   ``kb.query`` returned at least one entry above relevance threshold 0.6.

The widget is registered in the dashboard widget registry and its rendered
summary is included in the daily digest email/summary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, List, Optional, Protocol, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

WIDGET_ID = "knowledge_coverage"
WIDGET_TITLE = "Knowledge Coverage"
SPARKLINE_DAYS = 7
TOP_N_TASK_TYPES = 5
HIGH_VOLUME_THRESHOLD = 50  # daily tasks; above this, 0% coverage is an alert
SPARKLINE_BARS = "▁▂▃▄▅▆▇█"

# Panel 1 — coverage ratio over the signature window
COVERAGE_WINDOW_DAYS = 30
COVERAGE_TARGET = 0.8

# Panel 2 — top signatures bar chart
TOP_N_SIGNATURES = 10
BAR_WIDTH = 24
COVERED_CHAR = "█"
UNCOVERED_CHAR = "░"

# Panel 3 — retrieval hit rate
RELEVANCE_THRESHOLD = 0.6
HIT_RATE_DAYS = SPARKLINE_DAYS


# --------------------------------------------------------------------------
# Data access protocol (implemented by the KB / task-store adapters)
# --------------------------------------------------------------------------


class KnowledgeCoverageStore(Protocol):
    def kb_entry_count(self) -> int: ...

    def kb_entry_counts_last_days(self, days: int) -> List[int]: ...

    def task_type_volumes(self, days: int = 1) -> Dict[str, int]: ...

    def entries_with_signature_by_task_type(self) -> Dict[str, int]: ...

    # -- panel 1: signature coverage --------------------------------------

    def distinct_signature_count(self, days: int = COVERAGE_WINDOW_DAYS) -> int: ...

    def distinct_signatures_with_entry(
        self, days: int = COVERAGE_WINDOW_DAYS
    ) -> int: ...

    # -- panel 2: per-signature volumes -----------------------------------

    def signature_volumes(
        self, days: int = COVERAGE_WINDOW_DAYS, limit: int = TOP_N_SIGNATURES
    ) -> List[Tuple[str, int]]: ...

    def signatures_with_entry(self, signatures: Sequence[str]) -> List[str]: ...

    # -- panel 3: retrieval hit rate --------------------------------------

    def retrieval_hit_rates(
        self, days: int = HIT_RATE_DAYS, threshold: float = RELEVANCE_THRESHOLD
    ) -> List[float]: ...


# --------------------------------------------------------------------------
# Value objects
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskTypeCoverage:
    task_type: str
    volume: int
    entries_with_signature: int

    @property
    def coverage_ratio(self) -> float:
        if self.volume <= 0:
            return 0.0
        return min(1.0, self.entries_with_signature / self.volume)

    @property
    def coverage_pct(self) -> str:
        return f"{self.coverage_ratio * 100:.0f}%"

    @property
    def is_uncovered_high_volume(self) -> bool:
        return self.volume > HIGH_VOLUME_THRESHOLD and self.entries_with_signature == 0


@dataclass(frozen=True)
class SignatureCoverage:
    """One row of the top-signature bar chart (panel 2)."""

    signature: str
    volume: int
    covered: bool

    @property
    def covered_bars(self) -> int:
        if not self.covered or self.volume <= 0:
            return 0
        return max(1, round(self.volume / max(1, self._scale) * BAR_WIDTH))

    @property
    def uncovered_bars(self) -> int:
        return max(0, BAR_WIDTH - self.covered_bars)

    _scale: int = field(default=1, compare=False, repr=False)


@dataclass
class KnowledgeCoverageData:
    total_entries: int
    growth_series: List[int]
    task_types: List[TaskTypeCoverage] = field(default_factory=list)

    # panel 1
    total_signatures: int = 0
    covered_signatures: int = 0

    # panel 2
    top_signatures: List[SignatureCoverage] = field(default_factory=list)

    # panel 3
    hit_rate_series: List[float] = field(default_factory=list)

    @property
    def growth_delta(self) -> int:
        if len(self.growth_series) < 2:
            return 0
        return self.growth_series[-1] - self.growth_series[0]

    @property
    def coverage_ratio(self) -> float:
        if self.total_signatures <= 0:
            return 0.0
        return min(1.0, self.covered_signatures / self.total_signatures)

    @property
    def coverage_pct(self) -> str:
        return f"{self.coverage_ratio * 100:.1f}%"

    @property
    def meets_target(self) -> bool:
        return self.coverage_ratio >= COVERAGE_TARGET

    @property
    def target_gap(self) -> float:
        return max(0.0, COVERAGE_TARGET - self.coverage_ratio)

    @property
    def hit_rate(self) -> float:
        if not self.hit_rate_series:
            return 0.0
        return sum(self.hit_rate_series) / len(self.hit_rate_series)

    @property
    def hit_rate_delta(self) -> float:
        if len(self.hit_rate_series) < 2:
            return 0.0
        return self.hit_rate_series[-1] - self.hit_rate_series[0]

    @property
    def uncovered_high_volume_signatures(self) -> List[str]:
        return [sc.signature for sc in self.top_signatures if not sc.covered]

    @property
    def alerts(self) -> List[str]:
        out: List[str] = []
        if self.total_entries == 0:
            out.append("Knowledge base is empty — no entries captured yet.")
        if self.total_signatures > 0 and not self.meets_target:
            out.append(
                f"Coverage ratio {self.coverage_pct} is below the "
                f"{COVERAGE_TARGET:.0%} target (gap {self.target_gap:.1%})."
            )
        for tc in self.task_types:
            if tc.is_uncovered_high_volume:
                out.append(