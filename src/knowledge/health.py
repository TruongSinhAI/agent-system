```python
#!/usr/bin/env python3
"""kb audit — nightly knowledge-base health job.

Reports:
  * entry count and growth rate
  * duplicate / near-duplicate ratio (MinHash similarity > 0.85)
  * entries untouched for 30+ days
  * retrieval hit rate (how often a query returns a used entry)

Emits warnings when:
  * growth stalls for 3 consecutive days
  * retrieval hit rate drops below 20%

Auto-prunes entries whose relevance score falls below 0.30.

Usage:
    kb audit [--dry-run] [--json] [--config PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

LOG = logging.getLogger("kb.audit")

# --- thresholds ---------------------------------------------------------------
MINHASH_SIMILARITY_THRESHOLD = 0.85
STALE_DAYS = 30
GROWTH_STALL_DAYS = 3
HIT_RATE_FLOOR = 0.20
RELEVANCE_PRUNE_FLOOR = 0.30
MINHASH_NUM_PERM = 128
MINHASH_BANDS = 32
DEFAULT_DB = os.environ.get("KB_DB", "kb.sqlite3")

log = logging.getLogger(__name__)


# --- MinHash ------------------------------------------------------------------
def shingles(text: str, k: int = 5) -> set[str]:
    """Character k-shingles, lowercased and whitespace-normalised."""
    norm = " ".join(text.lower().split())
    if len(norm) <= k:
        return {norm} if norm else set()
    return {norm[i : i + k] for i in range(len(norm) - k + 1)}


def minhash(signatures: dict[int, set[str]], num_perm: int = MINHASH_NUM_PERM) -> list[int]:
    """Compute a fixed-length MinHash signature for each entry id."""
    out: dict[int, list[int]] = {}
    for eid, sh in signatures.items():
        if not sh:
            out[eid] = [0] * num_perm
            continue
        sig = []
        for i in range(num_perm):
            seed = f"{i}\0".encode()
            sig.append(min((hash((seed, s)) & 0xFFFFFFFFFFFFFFFF) for s in sh))
        out[eid] = sig
    return out


def band_buckets(sig: Sequence[int], bands: int = MINHASH_BANDS) -> list[tuple]:
    rows = len(sig) // bands
    return [tuple(sig[i * rows : (i + 1) * rows]) for i in range(bands)]


def similarity(sig_a: Sequence[int], sig_b: Sequence[int]) -> float:
    if not sig_a or not sig_b:
        return 0.0
    return sum(1 for x, y in zip(sig_a, sig_b) if x == y) / len(sig_a)


# --- report model ------------------------------------------------------------
@dataclass
class AuditReport:
    generated_at: str
    entry_count: int
    growth_rate: float
    growth_stalled: bool
    duplicate_ratio: float
    near_duplicate_pairs: int
    stale_count: int
    hit_rate: float
    hit_rate_low: bool
    pruned: int
    warnings: list[str] = field(default_factory=list)


# --- job ---------------------------------------------------------------------
def run_audit(db_path: str = DEFAULT_DB, dry_run: bool = False) -> AuditReport:
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    warnings: list[str] = []

    entries = conn.execute(
        "SELECT id, body, last_used_at, relevance FROM entries"
    ).fetchall()
    entry_count = len(entries)

    # 1. growth rate over the trailing 30 days, and a 3-day stall check
    since = now - timedelta(days=30)
    added_30d = conn.execute(
        "SELECT COUNT(*) c FROM entries WHERE created_at >= ?", (since.isoformat(),)
    ).fetchone()["c"]
    growth_rate = added_30d / 30.0 if entry_count else 0.0

    daily = [
        r["d"]
        for r in conn.execute(
            "SELECT date(created_at) d, COUNT(*) c FROM entries "
            "WHERE created_at >= date('now','-? day') GROUP BY d",
            (GROWTH_STALL_DAYS,),
        )
    ]
    recent_days = {(now - timedelta(days=i)).date().isoformat() for i in range(GROWTH_STALL_DAYS)}
    growth_stalled = not (recent_days & set(daily))
    if growth_stalled:
        warnings.append(
            f"growth stalled: no entries created in the last {GROWTH_STALL_DAYS} days"
        )

    # 2. duplicate / near-duplicate ratio
    sigs = minhash({r["id"]: shingles(r["body"] or "") for r in entries})
    buckets: dict[tuple, list[int]] = {}
    for eid, sig in sigs.items():
        for b in band_buckets(sig):
            buckets.setdefault(b, []).append(eid)
    pairs: set[tuple[int, int]] = set()
    for group in buckets.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                pairs.add((min(group[i], group[j]), max(group[i], group[j])))
    near_pairs = [
        p for p in pairs if similarity(sigs[p[0]], sigs[p[1]]) > MINHASH_SIMILARITY_THRESHOLD
    ]
    duplicate_ratio = len(near_pairs) / entry_count if entry_count else 0.0

    # 3. stale entries
    cutoff = (now - timedelta(days=STALE_DAYS)).isoformat()
    stale_count = conn.execute(
        "SELECT COUNT(*) c FROM entries WHERE last_used_at IS NULL OR last_used_at < ?",
        (cutoff,),
    ).fetchone()["c"]

    # 4. retrieval hit rate
    row = conn.execute(
        "SELECT COUNT(*) total, SUM(CASE WHEN returned_entry_id IS NOT NULL "
        "AND used = 1 THEN 1 ELSE 0 END) hits FROM queries "
        "WHERE created_at >= ?",
        (since.isoformat(),),
    ).fetchone()
    hit_rate = (row["hits"] or 0) / row["total"] if row["total"] else 0.0
    hit_rate_low = hit_rate < HIT_RATE_FLOOR
    if hit_rate_low:
        warnings.append(
            f"retrieval hit rate {hit_rate:.1%} below floor {HIT_RATE_FLOOR:.0%}"
        )

    # 5. auto-prune low-relevance entries
    prune_ids = [
        r["id"] for r in entries if (r["relevance"] or 0.0) < RELEVANCE_PRUNE_FLOOR
    ]
    if prune_ids and not dry_run:
        conn.executemany("DELETE FROM entries WHERE id = ?", [(i,) for i in prune_ids])
        conn.commit()
    LOG.info("pruned %d entries below relevance %.2f", len(prune_ids), RELEVANCE_PRUNE_FLOOR)

    report = AuditReport(
        generated_at=now.isoformat(),
        entry_count=entry_count,
        growth_rate=round(growth_rate, 4),
        growth_stalled=growth_stalled,
        duplicate_ratio=round(duplicate_ratio, 4),
        near_duplicate_pairs=len(near_pairs),
        stale_count=stale_count,
        hit_rate=round(hit_rate, 4),
        hit_rate_low=hit_rate_low,
        pruned=len(prune_ids),
        warnings=warnings,
    )

    for w in warnings:
        LOG.warning("kb audit: %s", w)
    LOG.info(
        "kb audit: entries=%d growth=%.2f/day dup_ratio=%.2f stale=%d hit_rate=%.2f pruned=%d",
        report.entry_count,
        report.growth_rate,
        report.duplicate_ratio,
        report.stale_count,
        report.hit_rate,
        report.pruned,
    )
    conn.close()
    return report


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kb audit", description="Nightly knowledge-base audit.")
    ap.add