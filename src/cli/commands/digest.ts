```python
#!/usr/bin/env python3
"""system digest — weekly aggregation report over task + retrieval telemetry.

Reads:
  data/metrics/quality.jsonl   — one JSON object per task run
  data/kb/retrieval_log.jsonl  — one JSON object per KB retrieval

Emits a markdown or JSON weekly digest into reports/digest/.

Usage:
  system digest [--window 7d] [--format md|json] [--out DIR] [--dry-run]

Scheduled via cron at 07:00 Monday (see cron/entries below).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
QUALITY_LOG = ROOT / "data" / "metrics" / "quality.jsonl"
RETRIEVAL_LOG = ROOT / "data" / "kb" / "retrieval_log.jsonl"
REPORT_DIR = ROOT / "reports" / "digest"

WINDOW_RE = re.compile(r"^(\d+)\s*([mhdw])$", re.IGNORECASE)
UNIT_DAYS = {"m": 1 / 30, "h": 1 / 24, "d": 1, "w": 7}


# --------------------------------------------------------------------------
# window parsing
# --------------------------------------------------------------------------
def parse_window(spec: str, now: dt.datetime) -> Tuple[dt.datetime, dt.datetime]:
    m = WINDOW_RE.match(spec.strip())
    if not m:
        raise ValueError(f"bad --window {spec!r}; expected e.g. 7d, 24h, 2w")
    n, unit = int(m.group(1)), m.group(2).lower()
    delta = dt.timedelta(days=n * UNIT_DAYS[unit])
    return now - delta, now


# --------------------------------------------------------------------------
# io
# --------------------------------------------------------------------------
def read_jsonl(path: Path, start: dt.datetime, end: dt.datetime) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                print(f"warn: {path}:{lineno} unparsable, skipped", file=sys.stderr)
                continue
            ts = parse_ts(obj.get("ts") or obj.get("timestamp"))
            if ts is None or not (start <= ts <= end):
                continue
            rows.append(obj)
    return rows


def parse_ts(value: Any) -> Optional[dt.datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, tz=dt.timezone.utc)
    try:
        ts = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return ts if ts.tzinfo else ts.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# stats
# --------------------------------------------------------------------------
def percentile(values: Iterable[float], q: float) -> float:
    vals = sorted(values)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return float(vals[0])
    pos = (len(vals) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(vals) - 1)
    frac = pos - lo
    return float(vals[lo] * (1 - frac) + vals[hi] * frac)


def pct(n: int, d: int) -> float:
    return round(100.0 * n / d, 1) if d else 0.0


def build_digest(tasks: List[Dict[str, Any]], hits: List[Dict[str, Any]],
                start: dt.datetime, end: dt.datetime) -> Dict[str, Any]:
    by_type: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in tasks:
        by_type[str(t.get("task_type") or "unknown")].append(t)

    per_type = {}
    for ttype, rows in by_type.items():
        lat = [float(r.get("latency_ms") or 0) for r in rows]
        toks = [int(r.get("tokens") or 0) for r in rows]
        ok = sum(1 for r in rows if r.get("status") == "success")
        qp = sum(1 for r in rows if r.get("quality_pass") is True)
        per_type[ttype] = {
            "runs": len(rows),
            "success_rate": pct(ok, len(rows)),
            "quality_pass_rate": pct(qp, len(rows)),
            "latency_p50_ms": round(percentile(lat, 0.50), 1),
            "latency_p95_ms": round(percentile(lat, 0.95), 1),
            "tokens": sum(toks),
        }

    top_types = sorted(per_type.items(), key=lambda kv: kv[1]["runs"], reverse=True)[:10]

    hit_counts = Counter(str(h.get("doc_id") or h.get("title") or "unknown") for h in hits)
    zero_hits = Counter(
        str(h.get("query") or "").strip().lower()
        for h in hits
        if not h.get("results") and str(h.get("query") or "").strip()
    )

    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "totals": {
            "task_runs": len(tasks),
            "retrievals": len(hits),
            "tokens": sum(int(t.get("tokens") or 0) for t in tasks),
        },
        "top_task_types": [
            {"task_type": k, **v} for k, v in top_types
        ],
        "top_retrieval_hits": [
            {"doc_id": k, "hits": v} for k, v in hit_counts.most_common(5)
        ],
        "zero_hit_queries": [
            {"query": k, "count": v} for k, v in zero_hits.most_common(5)
        ],
        "recommendations": recommendations(per_type, hit_counts, zero_hits),
    }


def recommendations(per_type: Dict[str, Dict[str, Any]],
                    hit_counts: Counter, zero_hits: Counter) -> List[str]:
    recs: List[str] = []

    uncovered = [
        (t, v) for t, v in per_type.items()
        if v["runs"] >= 5 and t not in hit_counts and t not in zero_hits
    ]
    uncovered.sort(key=lambda kv: kv[1]["runs"], reverse=True)
    for t, v in uncovered[:2]:
        recs.append(
            f"task_type {t} has {v['runs']} runs and 0 KB entries — "
            f"candidate for a heuristic"
        )

    weak = [
        (t, v) for t, v in per_type.items()
        if v["runs"] >= 5 and v["quality_pass_rate"] < 70.0
    ]
    weak.sort(key=lambda kv: kv[1]["quality_pass_rate"])
    for t, v in weak[:1]:
        recs.append(
            f"task_type {t} passes quality only {v['quality_pass_rate']}% of the time "
            f"across {v['runs']} runs — review its prompt/validator"
        )

    if zero_hits:
        q, n = zero_hits.most_common(1)[0]
        recs.append(
            f"query {q!r} returned zero hits {n}× — seed a KB entry for it"
        )

    return recs[:3]


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def render_md(d: Dict[str, Any]) -> str:
    w = d["window"]
    out = [
        f"# Weekly digest — {w['start'][:10]} → {w['end'][:10]}",
        "",
        f"Task runs: **{d['totals']['task_runs']}** · "
        f"Retrievals: **{d['totals']['retrievals']}** · "
        f"Tokens: **{d['totals']['tokens']}**",
        "",
        "## Top 10 task types by