```python
#!/usr/bin/env python3
"""Nightly knowledge consolidation job.

Usage:
    python consolidate.py --nightly

Behaviour:
  1. Load knowledge entries (JSON) from `knowledge/entries.json`.
  2. Cluster entries by trigger_signature similarity (Jaccard > 0.6).
  3. Merge each cluster into a single generalized entry:
       - hit_count  = sum of member hit_counts
       - confidence = mean of member confidences
       - trigger_signature = union of member signatures
       - rule text = most frequent / most general member rule
  4. Prune entries unused for 30 days unless hit_count >= 3.
  5. Write `knowledge/curated.md` — human-readable digest of the top 20
     highest-confidence generalized rules.
  6. Append merge/prune counts to `logs/consolidation.log`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Sequence, Set

KNOWLEDGE_DIR = "knowledge"
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.json")
CURATED_PATH = os.path.join(KNOWLEDGE_DIR, "curated.md")
LOG_PATH = os.path.join("logs", "consolidation.log")

JACCARD_THRESHOLD = 0.6
STALE_DAYS = 30
STALE_MIN_HITS = 3
DIGEST_SIZE = 20


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def signatures(entry: Dict) -> List[str]:
    sig = entry.get("trigger_signature") or []
    if isinstance(sig, str):
        sig = [tok for tok in sig.replace(",", " ").split() if tok]
    return [str(t).lower() for t in sig]


def cluster_entries(entries: Sequence[Dict]) -> List[List[Dict]]:
    """Single-pass agglomerative clustering on Jaccard similarity."""
    clusters: List[List[Dict]] = [[e] for e in entries]
    merged = True
    while merged:
        merged = False
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                si = set().union(*[set(signatures(e)) for e in clusters[i]])
                sj = set().union(*[set(signatures(e)) for e in clusters[j]])
                if jaccard(si, sj) > JACCARD_THRESHOLD:
                    clusters[i].extend(clusters[j])
                    del clusters[j]
                    merged = True
                    break
            if merged:
                break
    return clusters


def generalize(members: List[Dict]) -> Dict:
    sig: Set[str] = set()
    for m in members:
        sig.update(signatures(m))
    confidences = [float(m.get("confidence", 0.0)) for m in members]
    rules = Counter(m.get("rule", "").strip() for m in members if m.get("rule"))
    last_used = max(
        (m.get("last_used") or m.get("created") or "" for m in members),
        default="",
    )
    return {
        "id": members[0].get("id"),
        "rule": rules.most_common(1)[0][0] if rules else "",
        "trigger_signature": sorted(sig),
        "hit_count": sum(int(m.get("hit_count", 0)) for m in members),
        "confidence": round(sum(confidences) / len(confidences), 4) if confidences else 0.0,
        "last_used": last_used,
        "generalized_from": len(members),
    }


def is_stale(entry: Dict, cutoff: datetime) -> bool:
    raw = entry.get("last_used") or entry.get("created")
    if not raw:
        return False
    try:
        used = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    return used < cutoff and int(entry.get("hit_count", 0)) < STALE_MIN_HITS


def write_digest(rules: Sequence[Dict], path: str) -> None:
    top = sorted(rules, key=lambda r: r.get("confidence", 0.0), reverse=True)[:DIGEST_SIZE]
    lines = [
        "# Curated Knowledge",
        "",
        f"_Generated {datetime.utcnow().isoformat()}Z — top {len(top)} rules by confidence._",
        "",
    ]
    for idx, rule in enumerate(top, 1):
        lines.append(f"## {idx}. {rule.get('rule', '(unnamed)')}")
        lines.append("")
        lines.append(f"- confidence: {rule.get('confidence', 0.0)}")
        lines.append(f"- hit_count: {rule.get('hit_count', 0)}")
        sig = rule.get("trigger_signature") or []
        lines.append(f"- triggers: {', '.join(sig) if sig else '—'}")
        lines.append("")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def log(message: str) -> None:
    os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
    stamp = datetime.utcnow().isoformat(timespec="seconds")
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(f"[{stamp}Z] {message}\n")


# --------------------------------------------------------------------------- #
# job
# --------------------------------------------------------------------------- #
def nightly() -> int:
    if not os.path.exists(ENTRIES_PATH):
        log("skip: no entries file at %s" % ENTRIES_PATH)
        return 0

    with open(ENTRIES_PATH, encoding="utf-8") as fh:
        entries = json.load(fh)

    clusters = cluster_entries(entries)
    merged_entries = [generalize(c) if len(c) > 1 else c[0] for c in clusters]
    merges = sum(len(c) - 1 for c in clusters if len(c) > 1)

    cutoff = datetime.utcnow() - timedelta(days=STALE_DAYS)
    kept = [e for e in merged_entries if not is_stale(e, cutoff)]
    pruned = len(merged_entries) - len(kept)

    os.makedirs(KNOWLEDGE_DIR, exist_ok=True)
    with open(ENTRIES_PATH, "w", encoding="utf-8") as fh:
        json.dump(kept, fh, indent=2, sort_keys=True)

    write_digest(kept, CURATED_PATH)
    log("nightly: clusters=%d merges=%d pruned=%d kept=%d" %
        (len(clusters), merges, pruned, len(kept)))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Knowledge consolidation job")
    parser.add_argument("--nightly", action="store_true",
                        help="run the nightly consolidation pass")
    args = parser.parse_args(argv)
    if args.nightly:
        return nightly()
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
```