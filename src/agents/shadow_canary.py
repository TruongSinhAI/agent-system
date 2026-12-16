"""Shadow-mode canary agent.

Runs a candidate prompt/rule variant in parallel with the production path for a
configurable fraction (default 5%) of sampled tasks, records the candidate
output plus any assertion mismatch against the production result, and appends
one JSON record per sampled task to ``experiments/shadow.jsonl``.

``canary report --promote-threshold 0.98`` promotes a variant only when it
matches production on >= 98% of the sampled tasks *and* its cost or latency is
no worse than production's.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

DEFAULT_SAMPLE_RATE = 0.05
DEFAULT_SHADOW_LOG = os.path.join("experiments", "shadow.jsonl")
DEFAULT_PROMOTE_THRESHOLD = 0.98

# --------------------------------------------------------------------------- #
# Record schema
# --------------------------------------------------------------------------- #


@dataclass
class ShadowRecord:
    """One sampled task, evaluated by both production and candidate."""

    task_id: str
    variant: str
    sampled_at: float
    sample_rate: float
    production: Dict[str, Any]
    candidate: Dict[str, Any]
    match: bool
    mismatch: Optional[Dict[str, Any]] = None
    cost_delta: float = 0.0
    latency_delta: float = 0.0
    promoted: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, default=str)


@dataclass
class VariantStats:
    variant: str
    sampled: int = 0
    matched: int = 0
    mismatches: List[Dict[str, Any]] = field(default_factory=list)
    prod_cost: List[float] = field(default_factory=list)
    cand_cost: List[float] = field(default_factory=list)
    prod_latency: List[float] = field(default_factory=list)
    cand_latency: List[float] = field(default_factory=list)

    @property
    def match_rate(self) -> float:
        return (self.matched / self.sampled) if self.sampled else 0.0

    @property
    def mean_cost_delta(self) -> float:
        return statistics.fmean(self.cand_cost) - statistics.fmean(self.prod_cost) if self.sampled else 0.0

    @property
    def mean_latency_delta(self) -> float:
        return statistics.fmean(self.cand_latency) - statistics.fmean(self.prod_latency) if self.sampled else 0.0


# --------------------------------------------------------------------------- #
# Sampling
# --------------------------------------------------------------------------- #


def should_sample(task_id: str, sample_rate: float, rng: random.Random) -> bool:
    """Deterministic per-task sampling so replays agree across processes."""
    if sample_rate >= 1.0:
        return True
    if sample_rate <= 0.0:
        return False
    digest = hashlib.sha256(f"canary:{task_id}".encode()).digest()
    bucket = int.from_bytes(digest[:8], "big") / float(1 << 64)
    return bucket < sample_rate


# --------------------------------------------------------------------------- #
# Agent
# --------------------------------------------------------------------------- #


class ShadowCanaryAgent:
    """Wraps a production callable and shadows it with candidate variants."""

    def __init__(
        self,
        production: Callable[[Dict[str, Any]], Dict[str, Any]],
        candidates: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]],
        assert_fn: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Optional[Dict[str, Any]]]] = None,
        log_path: str = DEFAULT_SHADOW_LOG,
        sample_rate: float = DEFAULT_SAMPLE_RATE,
        seed: Optional[int] = None,
        max_workers: int = 8,
    ) -> None:
        self.production = production
        self.candidates = candidates
        self.assert_fn = assert_fn or default_assert
        self.log_path = log_path
        self.sample_rate = sample_rate
        self.rng = random.Random(seed)
        self.max_workers = max_workers
        self._lock = threading.Lock()

    # -- execution ---------------------------------------------------------- #

    def run(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """Execute production; shadow any sampled variant in parallel."""
        task_id = str(task.get("task_id") or _auto_id(task))
        result = _timed(self.production, task)

        if not should_sample(task_id, self.sample_rate, self.rng):
            return result

        variants = list(self.candidates)
        if not variants:
            return result

        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(variants))) as pool:
            futures = {name: pool.submit(_timed, fn, task) for name, fn in self.candidates.items()}
            for name, future in futures.items():
                cand = future.result()
                self._record(task_id, name, task, result, cand)

        return result

    def run_many(self, tasks: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [self.run(t) for t in tasks]

    # -- logging ------------------------------------------------------------ #

    def _record(
        self,
        task_id: str,
        variant: str,
        task: Dict[str, Any],
        prod: Dict[str, Any],
        cand: Dict[str, Any],
    ) -> ShadowRecord:
        mismatch = self.assert_fn(prod, cand)
        record = ShadowRecord(
            task_id=task_id,
            variant=variant,
            sampled_at=time.time(),
            sample_rate=self.sample_rate,
            production=_strip(prod),
            candidate=_strip(cand),
            match=mismatch is None,
            mismatch=mismatch,
            cost_delta=float(cand.get("cost", 0.0)) - float(prod.get("cost", 0.0)),
            latency_delta=float(cand.get("latency_ms", 0.0)) - float(prod.get("latency_ms", 0.0)),
        )
        with self._lock:
            os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(record.to_json() + "\n")
        return record


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def default_assert(production: Dict[str, Any], candidate: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return a mismatch dict when candidate disagrees with production."""
    diffs: Dict[str, Any] = {}
    for key in ("output", "decision", "label", "score"):
        if key in production or key in candidate:
            if production.get(key) != candidate.get(key):
                diffs[key] = {"production": production.get(key), "candidate": candidate.get(key)}
    return diffs or None


def _timed(fn: Callable[[Dict[str, Any]], Dict[str, Any]], task: Dict[str, Any]) -> Dict[str, Any]:
    start = time.perf_counter()
    out = fn(task)
    out.setdefault("latency_ms", (time.perf_counter() - start) * 1000.0)
    return out


def _strip(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in payload.items() if k in ("output", "decision", "label", "score", "cost", "latency_ms")}


def _auto_id(task: Dict[str, Any]) -> str:
    return hashlib.sha1(json.dumps(task, sort_keys=True, default=str).encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Reporting / promotion
# --------------------------------------------------------------------------- #


def read_records(log_path: str = DEFAULT_SHADOW_LOG) -> List[ShadowRecord]:
    if not os.path.exists(log_path):
        return []
    records: List[ShadowRecord] = []
    with open(log_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(ShadowRecord(**json.loads(line)))
            except TypeError:
                continue
    return records


def aggregate(records: Sequence[ShadowRecord]) -> Dict[str, VariantStats]:
    stats: Dict[str, VariantStats] = {}
    for rec in records:
        s = stats.setdefault(rec.variant, VariantStats(variant=rec.variant))
        s.sampled += 1
        s.match