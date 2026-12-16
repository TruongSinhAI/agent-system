```python
"""
InsightDigester — scheduled weekly agent + dashboard widget.

Cron: weekly (Mondays 06:00 UTC).

Reads the last 7 days of runs and the knowledge base (KB), then:
  1. Clusters tasks by signature.
  2. Flags signatures with retry_count > 0 or p95 latency > 3x median.
  3. Detects signatures appearing > 20 times with no KB entry.
  4. Writes a markdown digest to reports/weekly_digest_<date>.md.
  5. Appends a `digest` entry to the KB.

Also exposes the dashboard widget 'Top 5 compounding patterns' rendering
signature, count, avg duration, and reuse delta week-over-week.
"""

from __future__ import annotations

import json
import os
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

REPORTS_DIR = Path(os.environ.get("INSIGHT_REPORTS_DIR", "reports"))
KB_PATH = Path(os.environ.get("INSIGHT_KB_PATH", "kb.json"))
WINDOW_DAYS = 7
UNDOCUMENTED_THRESHOLD = 20
LATENCY_OUTLIER_MULTIPLE = 3.0
TOP_N_PATTERNS = 5

CRON_SCHEDULE = "0 6 * * 1"  # weekly, Mondays 06:00 UTC


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Run:
    task_id: str
    signature: str
    started_at: datetime
    duration_ms: float
    retry_count: int = 0
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SignatureCluster:
    signature: str
    count: int
    durations_ms: List[float]
    retry_total: int
    last_seen: datetime
    first_seen: datetime

    @property
    def avg_duration_ms(self) -> float:
        return statistics.fmean(self.durations_ms) if self.durations_ms else 0.0

    @property
    def p95_latency_ms(self) -> float:
        if not self.durations_ms:
            return 0.0
        ordered = sorted(self.durations_ms)
        idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
        return ordered[idx]

    @property
    def max_retry_count(self) -> int:
        return self.retry_total


# --------------------------------------------------------------------------- #
# KB helpers
# --------------------------------------------------------------------------- #
def load_kb(path: Path = KB_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {"entries": {}, "digests": []}
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def save_kb(kb: Dict[str, Any], path: Path = KB_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(kb, fh, indent=2, sort_keys=True, default=str)


def kb_has_signature(kb: Dict[str, Any], signature: str) -> bool:
    return signature in kb.get("entries", {})


# --------------------------------------------------------------------------- #
# Clustering
# --------------------------------------------------------------------------- #
def cluster_runs(runs: Iterable[Run]) -> Dict[str, SignatureCluster]:
    buckets: Dict[str, List[Run]] = defaultdict(list)
    for run in runs:
        buckets[run.signature].append(run)

    clusters: Dict[str, SignatureCluster] = {}
    for signature, items in buckets.items():
        clusters[signature] = SignatureCluster(
            signature=signature,
            count=len(items),
            durations_ms=[r.duration_ms for r in items],
            retry_total=sum(r.retry_count for r in items),
            last_seen=max(r.started_at for r in items),
            first_seen=min(r.started_at for r in items),
        )
    return clusters


def flag_anomalies(
    clusters: Dict[str, SignatureCluster],
    median_p95: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Flag signatures with retry_count > 0 or p95 latency > 3x median."""
    if median_p95 is None:
        p95s = [c.p95_latency_ms for c in clusters.values() if c.count > 0]
        median_p95 = statistics.median(p95s) if p95s else 0.0

    flags: List[Dict[str, Any]] = []
    for cluster in clusters.values():
        reasons: List[str] = []
        if cluster.retry_total > 0:
            reasons.append(f"retry_count > 0 ({cluster.retry_total})")
        threshold = median_p95 * LATENCY_OUTLIER_MULTIPLE
        if threshold and cluster.p95_latency_ms > threshold:
            reasons.append(
                f"p95 {cluster.p95_latency_ms:.0f}ms > 3x median {median_p95:.0f}ms"
            )
        if reasons:
            flags.append(
                {
                    "signature": cluster.signature,
                    "count": cluster.count,
                    "avg_duration_ms": round(cluster.avg_duration_ms, 2),
                    "p95_latency_ms": round(cluster.p95_latency_ms, 2),
                    "retry_total": cluster.retry_total,
                    "reasons": reasons,
                }
            )
    return flags


def detect_undocumented(
    clusters: Dict[str, SignatureCluster], kb: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Signatures appearing > 20 times with no KB entry."""
    out = []
    for cluster in clusters.values():
        if cluster.count > UNDOCUMENTED_THRESHOLD and not kb_has_signature(kb, cluster.signature):
            out.append(
                {
                    "signature": cluster.signature,
                    "count": cluster.count,
                    "avg_duration_ms": round(cluster.avg_duration_ms, 2),
                }
              )
    return sorted(out, key=lambda d: d["count"], reverse=True)


# --------------------------------------------------------------------------- #
# Digest rendering
# --------------------------------------------------------------------------- #
def render_digest(
    digest_date: datetime,
    clusters: Dict[str, SignatureCluster],
    flags: List[Dict[str, Any]],
    undocumented: List[Dict[str, Any]],
) -> str:
    lines = [
        f"# Weekly Insight Digest — {digest_date:%Y-%m-%d}",
        "",
        f"Window: last {WINDOW_DAYS} days. Signatures observed: {len(clusters)}.",
        "",
        "## Flagged signatures",
        "",
    ]
    if flags:
        for f in flags:
            lines.append(
                f"- `{f['signature']}` — {f['count']} runs, "
                f"avg {f['avg_duration_ms']:.0f}ms, p95 {f['p95_latency_ms']:.0f}ms "
                f"({'; '.join(f['reasons'])})"
            )
    else:
        lines.append("- none")

    lines += ["", "## Undocumented high-frequency signatures", ""]
    if undocumented:
        for u in undocumented:
            lines.append(
                f"- `{u['signature']}` — {u['count']} runs, no KB entry"
            )
    else:
        lines.append("- none")

    lines += ["", "## Top 5 compounding patterns", ""]
    for row in top_compounding_patterns(clusters):
        lines.append(
            f"- `{row['signature']}` — count {row['count']}, "
            f"avg {row['avg_duration_ms']:.0f}ms, "
            f"reuse delta {row['reuse_delta']:+d}"
        )
    lines.append("")
    return "\n".join(lines)


def write_digest(markdown: str, digest_date: datetime) -> Path:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORTS_DIR / f"weekly_digest_{digest_date:%Y-%m-%d}.md"
    path.write_text(markdown, encoding="utf-8")
    return path


def append_kb_digest(kb: Dict[str, Any], digest_date: datetime, path: Path,
                     flags: List[Dict[str, Any]], undocumented: List[Dict[str, Any]]) -> None:
    kb.setdefault("digests", []).append(
        {
           