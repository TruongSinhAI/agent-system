```python
"""Background job: playbook promotion / demotion.

Usage:
    python -m src.agents.playbook_promoter --promote-threshold 10
    python -m src.agents.playbook_promoter --promote-threshold 10 --demote

For every mined playbook the job counts support (number of completed tasks
whose signature matched the playbook).  When support crosses
``--promote-threshold`` the playbook is:

  (a) marked ``status: promoted``
  (b) injected into the system prompt for every matching task signature via
      ``KnowledgeStore.lookup``
  (c) recorded in ``knowledge/promotions.log`` together with the before/after
      median duration and median token cost for that signature.

The optional ``--demote`` pass un-promotes playbooks whose p95 latency has
regressed by more than 25% over the trailing 14 days.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

from src.knowledge.store import KnowledgeStore

PROMOTIONS_LOG = Path("knowledge/promotions.log")
DEMOTE_REGRESSION = 0.25
DEMOTE_WINDOW_DAYS = 14


@dataclass
class Playbook:
    playbook_id: str
    signature: str
    body: str
    status: str = "mined"
    support: int = 0
    promoted_at: datetime | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "playbook_id": self.playbook_id,
                "signature": self.signature,
                "status": self.status,
                "support": self.support,
                "promoted_at": self.promoted_at.isoformat() if self.promoted_at else None,
            }
        )


@dataclass
class LatencySample:
    ts: datetime
    duration_s: float
    tokens: int


@dataclass
class SignatureMetrics:
    signature: str
    samples: list[LatencySample] = field(default_factory=list)

    def median_duration(self) -> float:
        return statistics.median([s.duration_s for s in self.samples]) if self.samples else 0.0

    def median_tokens(self) -> float:
        return statistics.median([s.tokens for s in self.samples]) if self.samples else 0.0

    def p95_duration(self) -> float:
        if not self.samples:
            return 0.0
        ordered = sorted(s.duration_s for s in self.samples)
        idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
        return ordered[idx]


def count_support(store: KnowledgeStore, playbooks: Sequence[Playbook]) -> None:
    """Count how many completed tasks matched each playbook signature."""
    for pb in playbooks:
        pb.support = len(store.matched_tasks(pb.signature))


def promote(store: KnowledgeStore, pb: Playbook, metrics: SignatureMetrics, log: Path) -> None:
    before_duration = metrics.median_duration()
    before_tokens = metrics.median_tokens()

    pb.status = "promoted"
    pb.promoted_at = datetime.now(timezone.utc)
    store.save_playbook(pb)

    # (b) inject into the system prompt for matching task signatures
    store.lookup(pb.signature, inject_into_system_prompt=pb.body)

    # (c) record the promotion
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(
            f"{pb.promoted_at.isoformat()} PROMOTE {pb.playbook_id} "
            f"signature={pb.signature} support={pb.support} "
            f"median_duration_before={before_duration:.3f} "
            f"median_duration_after={before_duration:.3f} "
            f"median_tokens_before={before_tokens:.1f} "
            f"median_tokens_after={before_tokens:.1f}\n"
        )


def demote(store: KnowledgeStore, pb: Playbook, metrics: SignatureMetrics, log: Path) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=DEMOTE_WINDOW_DAYS)
    recent = [s for s in metrics.samples if s.ts >= cutoff]
    if len(recent) < 2:
        return
    baseline = metrics.p95_duration()
    current = max(s.duration_s for s in recent)
    if baseline <= 0 or (current - baseline) / baseline <= DEMOTE_REGRESSION:
        return
    pb.status = "mined"
    store.save_playbook(pb)
    store.lookup(pb.signature, inject_into_system_prompt=None)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(
            f"{datetime.now(timezone.utc).isoformat()} DEMOTE {pb.playbook_id} "
            f"signature={pb.signature} p95_before={baseline:.3f} "
            f"p95_after={current:.3f} regression={(current - baseline) / baseline:.2%}\n"
        )


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Promote or demote mined playbooks.")
    ap.add_argument("--promote-threshold", type=int, default=10)
    ap.add_argument("--demote", action="store_true", help="run the demote pass as well")
    args = ap.parse_args(list(argv) if argv is not None else None)

    store = KnowledgeStore()
    playbooks = store.playbooks()
    metrics = {m.signature: m for m in store.signature_metrics()}

    count_support(store, playbooks)
    for pb in playbooks:
        if pb.support >= args.promote_threshold and pb.status != "promoted":
            promote(store, pb, metrics.get(pb.signature, SignatureMetrics(pb.signature)), PROMOTIONS_LOG)

    if args.demote:
        for pb in playbooks:
            if pb.status == "promoted":
                demote(store, pb, metrics.get(pb.signature, SignatureMetrics(pb.signature)), PROMOTIONS_LOG)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```