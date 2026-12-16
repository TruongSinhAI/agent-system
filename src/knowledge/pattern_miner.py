```python
"""kb mine — cluster success records into candidate reusable procedures.

Adds the `kb mine` subcommand to the `kb` CLI.

Behaviour
---------
1. Load every success record from the knowledge base store.
2. Group them by `task_type`.
3. For any task_type with >= 10 occurrences:
     * extract the most common tool-call sequence (mode of the
       normalized call sequences),
     * compute its median latency,
     * compute confidence = occurrence_count / total_of_that_type.
4. Write each candidate to knowledge/entries/ as an entry of
   kind 'procedure'.
5. With --dry-run, print the top 10 candidates ranked by
   frequency x median_latency_saved instead of writing anything.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ENTRIES_DIR = Path("knowledge/entries")
MIN_OCCURRENCES = 10
DRY_RUN_TOP_N = 10
BASELINE_LATENCY_MS = 500.0  # assumed naive (unstructured) run latency


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------
@dataclass
class SuccessRecord:
    task_type: str
    tool_calls: List[str]
    latency_ms: float
    record_id: str = ""
    meta: Dict[str, object] = field(default_factory=dict)


@dataclass
class ProcedureCandidate:
    task_type: str
    sequence: Tuple[str, ...]
    occurrence_count: int
    total_of_type: int
    median_latency_ms: float
    confidence: float

    @property
    def frequency(self) -> int:
        return self.occurrence_count

    @property
    def latency_saved_ms(self) -> float:
        return max(0.0, BASELINE_LATENCY_MS - self.median_latency_ms)

    @property
    def rank_score(self) -> float:
        """frequency x median_latency_saved — the dry-run ranking key."""
        return self.frequency * self.latency_saved_ms

    def slug(self) -> str:
        joined = "-".join(self.sequence)
        joined = re.sub(r"[^a-z0-9]+", "-", joined.lower()).strip("-")
        return f"procedure-{self.task_type.lower()}-{joined or 'generic'}"

    def to_entry(self) -> Dict[str, object]:
        return {
            "kind": "procedure",
            "slug": self.slug(),
            "task_type": self.task_type,
            "tool_sequence": list(self.sequence),
            "occurrence_count": self.occurrence_count,
            "total_of_type": self.total_of_type,
            "median_latency_ms": round(self.median_latency_ms, 3),
            "latency_saved_ms": round(self.latency_saved_ms, 3),
            "confidence": round(self.confidence, 4),
            "rank_score": round(self.rank_score, 3),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------
def load_success_records(store_dir: Path) -> List[SuccessRecord]:
    records: List[SuccessRecord] = []
    if not store_dir.exists():
        return records
    for path in sorted(store_dir.rglob("*.json")):
        try:
            blob = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        rows = blob if isinstance(blob, list) else [blob]
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("status") not in (None, "success"):
                continue
            task_type = row.get("task_type")
            if not task_type:
                continue
            calls = row.get("tool_calls") or row.get("calls") or []
            latency = row.get("latency_ms")
            records.append(
                SuccessRecord(
                    task_type=str(task_type),
                    tool_calls=[str(c) for c in calls],
                    latency_ms=float(latency) if latency is not None else 0.0,
                    record_id=str(row.get("id", path.stem)),
                    meta={k: v for k, v in row.items() if k not in
                          {"task_type", "tool_calls", "calls", "latency_ms", "id", "status"}},
                )
            )
    return records


# --------------------------------------------------------------------------
# mining
# --------------------------------------------------------------------------
def mine_candidates(records: Iterable[SuccessRecord]) -> List[ProcedureCandidate]:
    by_type: Dict[str, List[SuccessRecord]] = defaultdict(list)
    for rec in records:
        by_type[rec.task_type].append(rec)

    candidates: List[ProcedureCandidate] = []
    for task_type, recs in by_type.items():
        total = len(recs)
        if total < MIN_OCCURRENCES:
            continue

        seq_counter = Counter(tuple(r.tool_calls) for r in recs if r.tool_calls)
        if not seq_counter:
            continue
        sequence, count = seq_counter.most_common(1)[0]

        latencies = [r.latency_ms for r in recs if tuple(r.tool_calls) == sequence]
        median_latency = statistics.median(latencies) if latencies else 0.0

        candidates.append(
            ProcedureCandidate(
                task_type=task_type,
                sequence=sequence,
                occurrence_count=count,
                total_of_type=total,
                median_latency_ms=median_latency,
                confidence=count / total if total else 0.0,
            )
        )
    return candidates


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------
def write_entries(candidates: Sequence[ProcedureCandidate], out_dir: Path) -> List[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []
    for cand in candidates:
        path = out_dir / f"{cand.slug()}.json"
        path.write_text(json.dumps(cand.to_entry(), indent=2, sort_keys=True) + "\n")
        written.append(path)
    return written


def print_dry_run(candidates: Sequence[ProcedureCandidate], top_n: int = DRY_RUN_TOP_N) -> None:
    ranked = sorted(candidates, key=lambda c: c.rank_score, reverse=True)[:top_n]
    if not ranked:
        print("kb mine: no candidates (no task_type reached "
              f"{MIN_OCCURRENCES} occurrences).")
        return
    print(f"kb mine --dry-run: top {len(ranked)} candidates "
          f"by frequency x median_latency_saved\n")
    print(f"{'#':>2}  {'task_type':<24} {'freq':>5} {'med_ms':>8} "
          f"{'saved_ms':>9} {'conf':>6} {'score':>10}  sequence")
    for i, c in enumerate(ranked, 1):
        print(f"{i:>2}  {c.task_type:<24} {c.frequency:>5} "
              f"{c.median_latency_ms:>8.1f} {c.latency_saved_ms:>9.1f} "
              f"{c.confidence:>6.2f} {c.rank_score:>10.1f}  "
              f"{' -> '.join(c.sequence)}")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def cmd_mine(argv: List[str]) -> int:
    p = argparse.ArgumentParser(
        prog="kb mine",
        description="Cluster success records by task_type and emit candidate "
                    "reusable procedures.",
    )
    p.add_argument("--dry-run", action="store_true",
                   help=f"print the top {DRY_RUN_TOP_N} candidates ranked by "
                        "frequency x median_latency_saved; write nothing")
    p.add_argument("--store", default="knowledge/records",
                   help="directory of success records (default: knowledge/records)")
    p.add_argument("--out", default=str(ENTRIES_DIR),
                   help="entry directory (default: knowledge/entries)")
    p.add_argument("--min-occurrences", type=int, default=MIN_OCCURRENCES,
                   help=f"minimum occurrences per task_type (default: {MIN_OCCURRENCES})")
    p.add_argument("--top", type=int, default=DRY_RUN_TOP_N,
                   help=f"how many candidates to print with --