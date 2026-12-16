```python
"""KBHealthWidget — dashboard widget for knowledge-base health.

Renders four counters:
  * kb_entries_total          — number of KB entries currently indexed
  * kb_hit_rate               — % of tasks whose retrieval returned score > 0.6
  * kb_avg_injected_tokens    — mean tokens injected into task prompts
  * top_5_entries_by_seen_count — five most-retrieved entries

Daily snapshots are persisted to ``metrics/kb_history.csv`` so the widget can
draw a 30-day trend line for ``hit_rate``.
"""

from __future__ import annotations

import csv
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

HIT_RATE_THRESHOLD = 0.6
TREND_DAYS = 30
HISTORY_PATH = Path("metrics") / "kb_history.csv"
HISTORY_FIELDS = ["date", "hit_rate", "entries_total", "avg_injected_tokens"]


@dataclass
class RetrievalOutcome:
    """One retrieval attempt made on behalf of a task."""

    task_id: str
    scores: Sequence[float] = field(default_factory=tuple)
    injected_tokens: int = 0


@dataclass
class KBHealthWidget:
    """Aggregates KB retrieval telemetry and renders the dashboard widget."""

    title: str = "Knowledge Base Health"
    hit_threshold: float = HIT_RATE_THRESHOLD
    history_path: Path = HISTORY_PATH
    trend_days: int = TREND_DAYS

    _entries_total: int = 0
    _tasks_seen: int = 0
    _tasks_hit: int = 0
    _injected_tokens: int = 0
    _seen_counts: Counter = field(default_factory=Counter)

    # ------------------------------------------------------------------ ingest

    def record_entry_count(self, total: int) -> None:
        self._entries_total = max(0, int(total))

    def record_retrieval(self, outcome: RetrievalOutcome) -> None:
        self._tasks_seen += 1
        if outcome.scores and max(outcome.scores) > self.hit_threshold:
            self._tasks_hit += 1
        self._injected_tokens += max(0, int(outcome.injected_tokens))
        for entry_id in self._entry_ids_for(outcome):
            self._seen_counts[entry_id] += 1

    def record_retrievals(self, outcomes: Iterable[RetrievalOutcome]) -> None:
        for outcome in outcomes:
            self.record_retrieval(outcome)

    def _entry_ids_for(self, outcome: RetrievalOutcome) -> Tuple[str, ...]:
        return tuple(
            entry_id
            for entry_id, score in zip(outcome.entry_ids, outcome.scores)
            if score > self.hit_threshold
        )

    # --------------------------------------------------------------- counters

    @property
    def kb_entries_total(self) -> int:
        return self._entries_total

    @property
    def kb_hit_rate(self) -> float:
        if self._tasks_seen == 0:
            return 0.0
        return round(100.0 * self._tasks_hit / self._tasks_seen, 2)

    @property
    def kb_avg_injected_tokens(self) -> float:
        if self._tasks_seen == 0:
            return 0.0
        return round(self._injected_tokens / self._tasks_seen, 2)

    def top_5_entries_by_seen_count(self) -> List[Tuple[str, int]]:
        return self._seen_counts.most_common(5)

    # ------------------------------------------------------------- persistence

    def snapshot(self, day: Optional[date] = None) -> Tuple[str, float, int, float]:
        day = day or date.today()
        return (
            day.isoformat(),
            self.kb_hit_rate,
            self.kb_entries_total,
            self.kb_avg_injected_tokens,
        )

    def persist_snapshot(self, day: Optional[date] = None) -> Path:
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        row = self.snapshot(day)
        existing = self._read_history()
        existing = [r for r in existing if r["date"] != row[0]]
        existing.append(dict(zip(HISTORY_FIELDS, row)))
        existing.sort(key=lambda r: r["date"])
        with self.history_path.open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=HISTORY_FIELDS)
            writer.writeheader()
            writer.writerows(existing)
        return self.history_path

    def _read_history(self) -> List[dict]:
        if not self.history_path.exists():
            return []
        with self.history_path.open(newline="") as fh:
            return [
                {
                    "date": r["date"],
                    "hit_rate": float(r["hit_rate"]),
                    "entries_total": int(r["entries_total"]),
                    "avg_injected_tokens": float(r["avg_injected_tokens"]),
                }
                for r in csv.DictReader(fh)
                if r.get("date")
            ]

    def hit_rate_trend(self, days: Optional[int] = None) -> List[Tuple[str, float]]:
        """(date, hit_rate) pairs for the trailing ``days`` window, oldest first."""
        days = days or self.trend_days
        cutoff = (date.today() - timedelta(days=days - 1)).isoformat()
        return [
            (r["date"], r["hit_rate"])
            for r in self._read_history()
            if r["date"] >= cutoff
        ][-days:]

    # ---------------------------------------------------------------- render

    def render(self) -> str:
        lines = [
            self.title,
            f"kb_entries_total: {self.kb_entries_total}",
            f"kb_hit_rate: {self.kb_hit_rate:.2f}%",
            f"kb_avg_injected_tokens: {self.kb_avg_injected_tokens:.2f}",
            "top_5_entries_by_seen_count:",
        ]
        for entry_id, count in self.top_5_entries_by_seen_count():
            lines.append(f"  {entry_id}: {count}")
        trend = self.hit_rate_trend()
        if trend:
            lines.append(f"hit_rate_trend_{self.trend_days}d: " + " ".join(
                f"{d}={v:.2f}" for d, v in trend
            ))
        return "\n".join(lines)

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.render()
```