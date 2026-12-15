```python
"""Success-pattern harvesting.

Walks the execution log for completed task traces, normalizes each trace into
a compact record, clusters records by task_type using embedding similarity, and
promotes the highest-frequency clusters into the knowledge base as
``success_pattern`` entries.

Scheduled on a daily cron and additionally after every 100th completed task.
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Iterator, Sequence

log = logging.getLogger(__name__)

HARVEST_INTERVAL_TASKS = 100
HARVEST_CRON = "0 3 * * *"  # daily at 03:00


@dataclass(frozen=True)
class TraceRecord:
    """Normalized view of one completed task trace."""

    task_type: str
    prompt_template: str
    tool_sequence: tuple[str, ...]
    duration_ms: int
    token_cost: int
    output_checksum: str
    task_id: str = field(compare=False, default="")

    def as_dict(self) -> dict:
        return {
            "task_type": self.task_type,
            "prompt_template": self.prompt_template,
            "tool_sequence": list(self.tool_sequence),
            "duration_ms": self.duration_ms,
            "token_cost": self.token_cost,
            "output_checksum": self.output_checksum,
        }


class Harvester:
    """Harvests recurring success patterns from completed task traces."""

    def __init__(self, execution_log, knowledge_base, embedder=None, top_n: int = 10):
        self.execution_log = execution_log
        self.knowledge_base = knowledge_base
        self.embedder = embedder
        self.top_n = top_n
        self._completed_since_last_run = 0

    # ------------------------------------------------------------------
    # Trace iteration / normalization
    # ------------------------------------------------------------------
    def _iter_completed_traces(self, days: int) -> Iterator[dict]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        for trace in self.execution_log.iterate():
            if trace.get("status") != "completed":
                continue
            ts = trace.get("completed_at")
            if ts is not None and ts < cutoff:
                continue
            yield trace

    @staticmethod
    def _checksum(payload) -> str:
        blob = repr(payload).encode("utf-8", errors="replace")
        return hashlib.sha256(blob).hexdigest()[:16]

    def _normalize(self, trace: dict) -> TraceRecord:
        steps = trace.get("tool_sequence") or trace.get("steps") or []
        return TraceRecord(
            task_type=trace.get("task_type", "unknown"),
            prompt_template=trace.get("prompt_template", ""),
            tool_sequence=tuple(s.get("tool", str(s)) if isinstance(s, dict) else str(s) for s in steps),
            duration_ms=int(trace.get("duration_ms", 0)),
            token_cost=int(trace.get("token_cost", 0)),
            output_checksum=self._checksum(trace.get("output")),
            task_id=trace.get("task_id", ""),
        )

    # ------------------------------------------------------------------
    # Clustering
    # ------------------------------------------------------------------
    def _cluster(self, records: Sequence[TraceRecord]) -> dict[str, list[TraceRecord]]:
        """Group records by task_type, then by embedding similarity."""
        by_type: dict[str, list[TraceRecord]] = defaultdict(list)
        for rec in records:
            by_type[rec.task_type].append(rec)

        clusters: dict[str, list[TraceRecord]] = defaultdict(list)
        for task_type, group in by_type.items():
            for rec in group:
                placed = False
                for bucket in clusters[task_type]:
                    if self._similar(rec, bucket[0]):
                        bucket.append(rec)
                        placed = True
                        break
                if not placed:
                    clusters[task_type].append([rec])
        return clusters

    def _similar(self, a: TraceRecord, b: TraceRecord, min_similarity: float) -> bool:
        if a.tool_sequence != b.tool_sequence:
            return False
        if self.embedder is None:
            return a.prompt_template == b.prompt_template
        return self.embedder.similarity(a.prompt_template, b.prompt_template) >= min_similarity

    # ------------------------------------------------------------------
    # Harvest
    # ------------------------------------------------------------------
    def harvest_successes(self, days: int = 7, min_similarity: float = 0.85) -> int:
        records = [self._normalize(t) for t in self._iter_completed_traces(days)]
        if not records:
            log.info("harvest: no completed traces in last %s day(s)", days)
            return 0

        total = len(records)
        clusters = self._cluster(records)
        ranked = sorted(
            ((t, c) for t, cs in clusters.items() for c in cs),
            key=lambda tc: len(tc[1]),
            reverse=True,
        )[: self.top_n]

        written = 0
        for task_type, cluster in ranked:
            count = len(cluster)
            self.knowledge_base.write(
                kind="success_pattern",
                key=f"{task_type}:{cluster[0].output_checksum}",
                value=cluster[0].as_dict(),
                confidence=count / total,
                provenance=[r.task_id for r in cluster if r.task_id],
            )
            written += 1

        self._completed_since_last_run = 0
        log.info("harvest: wrote %s pattern(s) from %s traces", written, total)
        return written

    # ------------------------------------------------------------------
    # Scheduling hooks
    # ------------------------------------------------------------------
    def on_task_completed(self) -> int:
        self._completed_since_last_run += 1
        if self._completed_since_last_run >= HARVEST_INTERVAL_TASKS:
            return self.harvest_successes()
        return 0

    def cron_spec(self) -> str:
        return HARVEST_CRON

    def run_daily(self) -> int:
        return self.harvest_successes()
```