"""Knowledge CLI: `learn` command group.

Subcommands
-----------
learn distill --since 7d      cluster recent task traces into candidate entries
                              and append them to knowledge/candidates.jsonl
learn promote <id>            move a candidate into knowledge/base.jsonl
learn stats                   print entry count, hit_count and avg reuse per entry
learn prune --unused 30d      archive entries with zero hits for 30 days

`learn distill` is also wired into the nightly cron job list below, next to the
existing compaction job.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge"))
BASE_FILE = KNOWLEDGE_DIR / "base.jsonl"
CANDIDATES_FILE = KNOWLEDGE_DIR / "candidates.jsonl"
ARCHIVE_FILE = KNOWLEDGE_DIR / "archive.jsonl"
TRACES_DIR = Path(os.environ.get("TRACE_DIR", "traces"))

NIGHTLY_HOUR = 2  # 02:00 local time


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_duration(value: str) -> timedelta:
    """Parse a duration such as `7d`, `30d`, `12h`, `45m` or a bare day count."""
    value = value.strip().lower()
    if not value:
        raise ValueError("empty duration")
    units = {"d": "days", "h": "hours", "m": "minutes", "w": "weeks"}
    if value[-1] in units:
        n, unit = int(value[:-1]), units[value[-1]]
    else:
        n, unit = int(value), "days"
    return timedelta(**{unit: n})


def parse_ts(raw: str) -> datetime:
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def read_jsonl(path: Path) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                print(f"warn: skipping malformed line in {path}", file=sys.stderr)


def append_jsonl(path: Path, rows: Iterable[dict]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
            count += 1
    return count


def rewrite_jsonl(path: Path, rows: Iterable[dict]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    count = 0
    with tmp.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
            count += 1
    tmp.replace(path)
    return count


def read_traces(since: datetime) -> list[dict]:
    traces: list[dict] = []
    for path in sorted(TRACES_DIR.glob("*.jsonl")):
        for trace in read_jsonl(path):
            ts = trace.get("ts") or trace.get("created_at")
            if not ts:
                continue
            if parse_ts(str(ts)) >= since:
                trace["_source"] = path.name
                traces.append(trace)
    return traces


def cluster_key(trace: dict) -> str:
    """Stable cluster key: normalised task signature."""
    sig = trace.get("task") or trace.get("title") or trace.get("prompt") or ""
    sig = " ".join(str(sig).lower().split())
    tools = ",".join(sorted(set(trace.get("tools") or [])))
    return hashlib.sha1(f"{sig}|{tools}".encode()).hexdigest()[:12]


def make_entry(cluster: str, traces: list[dict]) -> dict:
    texts = [str(t.get("summary") or t.get("task") or "").strip() for t in traces]
    texts = [t for t in texts if t]
    return {
        "id": f"cand-{cluster}",
        "cluster": cluster,
        "text": texts[0] if texts else "",
        "evidence": [t.get("id") or t.get("_source") for t in traces][:10],
        "trace_count": len(traces),
        "hit_count": 0,
        "reuse": [],
        "created_at": now().isoformat(),
        "status": "candidate",
    }


# --------------------------------------------------------------------------- #
# subcommands
# --------------------------------------------------------------------------- #
def cmd_distill(args: argparse.Namespace) -> int:
    since = now() - parse_duration(args.since)
    traces = read_traces(since)
    if not traces:
        print(f"learn distill: no traces since {args.since}")
        return 0

    buckets: dict[str, list[dict]] = defaultdict(list)
    for trace in traces:
        buckets[cluster_key(trace)].append(trace)

    existing = {e.get("id") for e in read_jsonl(CANDIDATES_FILE)}
    candidates = [
        make_entry(cluster, group)
        for cluster, group in sorted(buckets.items(), key=lambda kv: -len(kv[1]))
        if make_entry(cluster, group)["id"] not in existing
    ]
    written = append_jsonl(CANDIDATES_FILE, candidates)
    print(
        f"learn distill: clustered {len(traces)} traces into {len(buckets)} groups, "
        f"wrote {written} candidates to {CANDIDATES_FILE} for review"
    )
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    entry_id = args.id
    remaining, found = [], None
    for entry in read_jsonl(CANDIDATES_FILE):
        if entry.get("id") == entry_id and found is None:
            entry["status"] = "base"
            entry["promoted_at"] = now().isoformat()
            found = entry
        else:
            remaining.append(entry)

    if found is None:
        print(f"learn promote: no candidate with id {entry_id}", file=sys.stderr)
        return 1

    append_jsonl(BASE_FILE, [found])
    rewrite_jsonl(CANDIDATES_FILE, remaining)
    print(f"learn promote: {entry_id} moved into {BASE_FILE}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    rows = list(read_jsonl(BASE_FILE)) + list(read_jsonl(CANDIDATES_FILE))
    if not rows:
        print("learn stats: no knowledge entries")
        return 0

    print(f"{'id':