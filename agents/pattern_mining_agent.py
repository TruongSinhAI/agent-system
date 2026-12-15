"""PatternMiningAgent — nightly miner over the knowledge base.

Reads ``knowledge/base.jsonl``, emits proposals to ``proposals.jsonl``.

Proposal kinds
--------------
``promote_to_agent``
    A recurring ``task_type`` cluster with ``count >= 10`` that has no
    dedicated templated agent yet.
``extract_macro``
    A tool-call sequence that appears in ``>80%`` of one cluster's entries;
    extracted as a reusable macro.
``archive``
    Entries with ``count == 1`` and ``age > 14 days``.

Every proposal carries an ``evidence`` block (the raw facts the decision was
made from) and a single-command ``apply`` action, e.g.::

    apply --promote-to-agent invoice_processor
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

KNOWLEDGE_BASE = Path("knowledge/base.jsonl")
PROPOSALS_OUT = Path("proposals.jsonl")

# --- thresholds -----------------------------------------------------------
PROMOTE_MIN_COUNT = 10
MACRO_MIN_COVERAGE = 0.80          # strictly greater than
ARCHIVE_MAX_COUNT = 1
ARCHIVE_MIN_AGE_DAYS = 14

# --- schedule -------------------------------------------------------------
SCHEDULE = "15 2 * * *"            # nightly, 02:15 server time


@dataclass
class Entry:
    task_type: str
    tool_calls: tuple[str, ...]
    count: int
    age_days: float
    entry_id: str
    raw: dict = field(repr=False, default_factory=dict)

    @classmethod
    def parse(cls, line: str) -> "Entry":
        rec = json.loads(line)
        ts = rec.get("last_seen") or rec.get("created_at")
        age = 0.0
        if ts:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
        return cls(
            task_type=rec["task_type"],
            tool_calls=tuple(rec.get("tool_calls", [])),
            count=int(rec.get("count", 1)),
            age_days=age,
            entry_id=rec["id"],
            raw=rec,
        )


def slugify(task_type: str) -> str:
    return task_type.strip().lower().replace(" ", "_").replace("-", "_")


# --- detectors -------------------------------------------------------------

def detect_promotions(by_cluster: dict[str, list[Entry]]) -> Iterator[dict]:
    for task_type, entries in sorted(by_cluster.items()):
        total = sum(e.count for e in entries)
        if total < PROMOTE_MIN_COUNT:
            continue
        name = slugify(task_type)
        yield {
            "kind": "promote_to_agent",
            "agent_name": name,
            "task_type": task_type,
            "evidence": {
                "cluster": task_type,
                "count": total,
                "entries": len(entries),
                "threshold": PROMOTE_MIN_COUNT,
                "top_tools": [t for t, _ in Counter(
                    tc for e in entries for tc in e.tool_calls
                ).most_common(5)],
                "sample_entry_ids": [e.entry_id for e in entries[:3]],
            },
            "apply": f"apply --promote-to-agent {name}",
        }


def detect_macros(by_cluster: dict[str, list[Entry]]) -> Iterator[dict]:
    for task_type, entries in sorted(by_cluster.items()):
        if not entries:
            continue
        seq_counts = Counter(e.tool_calls for e in entries if e.tool_calls)
        for seq, hits in seq_counts.most_common():
            coverage = hits / len(entries)
            if coverage <= MACRO_MIN_COVERAGE:
                break
            name = f"macro_{slugify(task_type)}_{'_'.join(seq)}"
            yield {
                "kind": "extract_macro",
                "macro_name": name,
                "task_type": task_type,
                "sequence": list(seq),
                "evidence": {
                    "cluster": task_type,
                    "coverage": round(coverage, 4),
                    "hits": hits,
                    "cluster_size": len(entries),
                    "threshold": MACRO_MIN_COVERAGE,
                    "sample_entry_ids": [
                        e.entry_id for e in entries if e.tool_calls == seq
                    ][:3],
                },
                "apply": f"apply --extract-macro {name}",
            }


def detect_archival(entries: Iterable[Entry]) -> Iterator[dict]:
    for e in entries:
        if e.count != ARCHIVE_MAX_COUNT or e.age_days <= ARCHIVE_MIN_AGE_DAYS:
            continue
        yield {
            "kind": "archive",
            "entry_id": e.entry_id,
            "evidence": {
                "entry_id": e.entry_id,
                "task_type": e.task_type,
                "count": e.count,
                "age_days": round(e.age_days, 2),
                "thresholds": {
                    "max_count": ARCHIVE_MAX_COUNT,
                    "min_age_days": ARCHIVE_MIN_AGE_DAYS,
                },
            },
            "apply": f"apply --archive {e.entry_id}",
        }


# --- agent -----------------------------------------------------------------

class PatternMiningAgent:
    schedule = SCHEDULE

    def run(self) -> list[dict]:
        if not KNOWLEDGE_BASE.exists():
            return []
        entries = [
            Entry.parse(line)
            for line in KNOWLEDGE_BASE.read_text().splitlines()
            if line.strip()
        ]
        by_cluster: dict[str, list[Entry]] = defaultdict(list)
        for e in entries:
            by_cluster[e.task_type].append(e)

        proposals: list[dict] = []
        proposals += list(detect_promotions(by_cluster))
        proposals += list(detect_macros(by_cluster))
        proposals += list(detect_archival(entries))

        with PROPOSALS_OUT.open("w") as fh:
            for p in proposals:
                fh.write(json.dumps(p) + "\n")
        return proposals


if __name__ == "__main__":
    print(len(PatternMiningAgent().run()), "proposals written")