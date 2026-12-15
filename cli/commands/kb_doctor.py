```python
#!/usr/bin/env python3
"""kb-doctor -- knowledge base health audit and repair.

Audits the knowledge base (KB) and reports:

  1. Total entries and entries per category.
  2. Entries never retrieved in the last 30 days (stale prune candidates).
  3. Retrieval hit rate = retrievals actually used downstream / total retrievals.
  4. Duplicate and near-duplicate clusters.
  5. Coverage gaps = task_types executed more than 10 times with zero matching
     knowledge entries.

Repair (--fix):
  * prunes entries that were never retrieved and are older than 90 days
  * re-embeds entries whose similarity index is corrupted

Exit codes:
  0  healthy (or gaps within tolerance)
  1  coverage gaps exceed 20% of active task types  -> fails CI / cron
  2  the knowledge base could not be opened / audited

Usage:
    kb-doctor [--fix] [--report path] [--db path] [--json] [--quiet]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #

STALE_WINDOW_DAYS = 30          # "never retrieved in the last N days"
PRUNE_AGE_DAYS = 90             # --fix prunes never-retrieved entries older than this
COVERAGE_MIN_EXECUTIONS = 10    # task_types executed more than N times
COVERAGE_GAP_THRESHOLD = 0.20   # fail when gaps exceed 20% of active task types
NEAR_DUP_SIMILARITY = 0.92      # cosine similarity treated as "near duplicate"
EXACT_DUP_SIMILARITY = 0.995

DEFAULT_DB = os.environ.get("KB_PATH", "kb.sqlite3")

EXIT_OK = 0
EXIT_COVERAGE = 1
EXIT_ERROR = 2


# --------------------------------------------------------------------------- #
# Report model
# --------------------------------------------------------------------------- #


@dataclass
class InventoryReport:
    total_entries: int = 0
    active_entries: int = 0
    archived_entries: int = 0
    per_category: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_entries": self.total_entries,
            "active_entries": self.active_entries,
            "archived_entries": self.archived_entries,
            "entries_per_category": dict(sorted(self.per_category.items())),
        }


@dataclass
class StaleReport:
    window_days: int = STALE_WINDOW_DAYS
    never_retrieved_count: int = 0
    oldest_age_days: int = 0
    sample: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_days": self.window_days,
            "never_retrieved_count": self.never_retrieved_count,
            "oldest_age_days": self.oldest_age_days,
            "prune_candidates": self.sample,
        }


@dataclass
class HitRateReport:
    total_retrievals: int = 0
    used_retrievals: int = 0
    hit_rate: Optional[float] = None
    per_category: Dict[str, Tuple[int, int]] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_retrievals": self.total_retrievals,
            "used_retrievals": self.used_retrievals,
            "hit_rate": self.hit_rate,
            "hit_rate_pct": None if self.hit_rate is None else round(self.hit_rate * 100, 2),
            "per_category": {
                k: {"retrievals": v[0], "used": v[1]} for k, v in sorted(self.per_category.items())
            },
        }


@dataclass
class DuplicateCluster:
    representative: int
    members: List[int] = field(default_factory=list)
    similarity: float = 1.0
    kind: str = "exact"  # "exact" | "near"


@dataclass
class DuplicateReport:
    clusters: List[DuplicateCluster] = field(default_factory=list)

    @property
    def duplicate_entries(self) -> int:
        return sum(max(0, len(c.members) - 1) for c in self.clusters)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cluster_count": len(self.clusters),
            "redundant_entries": self.duplicate_entries,
            "clusters": [
                {
                    "kind": c.kind,
                    "representative": c.representative,
                    "members": c.members,
                    "similarity": round(c.similarity, 4),
                }
                for c in self.clusters
            ],
        }


@dataclass
class CoverageReport:
    min_executions: int = COVERAGE_MIN_EXECUTIONS
    active_task_types: int = 0
    gap_task_types: List[str] = field(default_factory=list)
    gap_ratio: float = 0.0
    threshold: float = COVERAGE_GAP_THRESHOLD

    @property
    def exceeded(self) -> bool:
        return self.gap_ratio > self.threshold

    def to_dict(self) -> Dict[str, Any]:
        return {
            "min_executions": self.min_executions,
            "active_task_types": self.active_task_types,
            "coverage_gap_count": len(self.gap_task_types),
            "coverage_gap_ratio": round(self.gap_ratio, 4),
            "coverage_gap_ratio_pct": round(self.gap_ratio * 100, 2),
            "threshold_pct": round(self.threshold * 100, 2),
            "threshold_exceeded": self.exceeded,
            "coverage_gaps": self.gap_task_types,
        }


@dataclass
class FixReport:
    pruned: int = 0
    re_embedded: int = 0
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"pruned": self.pruned, "re_embedded": self.re_embedded, "errors": self.errors}


@dataclass
class DoctorReport:
    db_path: str
    generated_at: str
    inventory: InventoryReport
    stale: StaleReport
    hit_rate: HitRateReport
    duplicates: DuplicateReport
    coverage: CoverageReport
    corrupted_index_entries: int = 0
    fixes: Optional[FixReport] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "db_path": self.db_path,
            "generated_at": self.generated_at,
            "inventory": self.inventory.to_dict(),
            "stale_entries": self.stale.to_dict(),
            "retrieval_hit_rate": self.hit_rate.to_dict(),
            "duplicates": self.duplicates.to_dict(),
            "coverage_gaps": self.coverage.to_dict(),
            "corrupted_index_entries": self.corrupted_index_entries,
        }
        if self.fixes is not None:
            out["fixes"] = self.fixes.to_dict()
        return out


# --------------------------------------------------------------------------- #
# DB helpers
# --------------------------------------------------------------------------- #


def _open(db_path: str) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"