"""kb insights — aggregate the knowledge base and run logs.

Usage:
    kb insights [--window 7d] [--top 20]
    kb insights --json
    kb insights --promote <signature>
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

KB_PATH = Path(".kb/entries.json")
RUN_LOG_PATH = Path(".kb/runs.jsonl")

HOT_PATH_THRESHOLD = 50
STALE_DAYS = 30
DEFAULT_WINDOW = "7d"
DEFAULT_TOP = 20

_WINDOW_RE = re.compile(r"^(\d+)\s*([mhdw])$")
_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}


@dataclass
class KBEntry:
    signature: str
    procedure: list[str] = field(default_factory=list)
    hit_count: int = 0
    last_used: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "KBEntry":
        return cls(
            signature=raw["signature"],
            procedure=list(raw.get("procedure", [])),
            hit_count=int(raw.get("hit_count", 0)),
            last_used=raw.get("last_used"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "signature": self.signature,
            "procedure": self.procedure,
            "hit_count": self.hit_count,
            "last_used": self.last_used,
        }


@dataclass
class RunRecord:
    signature: str
    tools: list[str]
    duration_s: float
    ts: str


def parse_window(text: str) -> timedelta:
    m = _WINDOW_RE.match(text.strip())
    if not m:
        raise ValueError(f"invalid window {text!r}; expected e.g. 7d, 36h, 2w")
    return timedelta(seconds=int(m.group(1)) * _UNIT_SECONDS[m.group(2)])


def parse_ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def load_kb(path: Path = KB_PATH) -> dict[str, KBEntry]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text() or "{}")
    entries = raw.get("entries", raw) if isinstance(raw, dict) else raw
    return {e.signature: e for e in (KBEntry.from_dict(e) for e in entries)}


def save_kb(entries: dict[str, KBEntry], path: Path = KB_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"entries": [e.to_dict() for e in entries.values()]}, indent=2))


def load_runs(path: Path = RUN_LOG_PATH, since: datetime | None = None) -> Iterator[RunRecord]:
    if not path.exists():
        return
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if since is not None and parse_ts(rec["ts"]) < since:
                continue
            yield RunRecord(
                signature=rec["signature"],
                tools=list(rec.get("tools", [])),
                duration_s=float(rec.get("duration_s", 0.0)),
                ts=rec["ts"],
            )


def aggregate(runs: Iterable[RunRecord], top: int) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    durations: defaultdict[str, list[float]] = defaultdict(list)
    for rec in runs:
        counts[rec.signature] += 1
        durations[rec.signature].append(rec.duration_s)
    rows = []
    for sig, n in counts.most_common(top):
        ds = durations[sig]
        rows.append(
            {
                "signature": sig,
                "count": n,
                "avg_duration_s": round(sum(ds) / len(ds), 3),
            }
        )
    return rows


def hot_paths(runs: Iterable[RunRecord], kb: dict[str, KBEntry], threshold: int = HOT_PATH_THRESHOLD) -> list[dict[str, Any]]:
    seq_counts: Counter[tuple[str, ...]] = Counter()
    for rec in runs:
        seq_counts[tuple(rec.tools)] += 1
    out = []
    for seq, n in seq_counts.most_common():
        if n <= threshold:
            continue
        sig = " -> ".join(seq)
        if sig in kb:
            continue
        out.append(
            {
                "signature": sig,
                "sequence": list(seq),
                "count": n,
                "recommendation": "promote to KB as reusable procedure",
            }
        )
    return out


def stale_entries(kb: dict[str, KBEntry], now: datetime, days: int = STALE_DAYS) -> list[dict[str, Any]]:
    cutoff = now - timedelta(days=days)
    out = []
    for entry in kb.values():
        if entry.last_used is None:
            continue
        last = parse_ts(entry.last_used)
        if last < cutoff:
            out.append(
                {
                    "signature": entry.signature,
                    "last_used": entry.last_used,
                    "days_idle": (now - last).days,
                }
            )
    return out


def promote(signature: str, kb: dict[str, KBEntry], path: Path = KB_PATH) -> KBEntry:
    if signature in kb:
        raise SystemExit(f"signature already in KB: {signature}")
    entry = KBEntry(signature=signature, procedure=signature.split(" -> "))
    kb[signature] = entry
    save_kb(kb, path)
    return entry


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="kb insights", description="Aggregate KB and run logs.")
    p.add_argument("--window", default=DEFAULT_WINDOW, help="lookback window, e.g. 7d (default: 7d)")
    p.add_argument("--top", type=int, default=DEFAULT_TOP, help="max signatures to report (default: 20)")
    p.add_argument("--json", action="store_true", dest="as_json", help="emit machine-readable JSON")
    p.add_argument("--promote", metavar="SIGNATURE", help="write a new KB entry for this signature")
    return p


def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    kb = load_kb()

    if args.promote:
        entry = promote(args.promote, kb)
        if not args.as_json:
            print(f"promoted {entry.signature}")
        else:
            print(json.dumps({"promoted": entry.to_dict()}))
        return 0

    now = datetime.now(timezone.utc)
    since = now - parse_window(args.window)
    runs = list(load_runs(since=since))

    payload = {
        "window": args.window,
        "since": since.isoformat(),
        "top_signatures": aggregate(runs, args.top),
        "hot_paths": hot_paths(runs, kb),
        "stale_entries": stale_entries(kb, now),
    }

    if args.as_json:
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Top {args.top} signatures (window {args.window})")
    for row in payload["top_signatures"]:
        print(f"  {row['count']:>5}x  {row['avg_duration_s']:>8.2f}s  {row['signature']}")
    print(f"\nHot paths (>{HOT_PATH_THRESHOLD} runs, not in KB)")
    for hp in payload["hot_paths"]:
        print(f"  {hp['count']:>5}x  {hp['signature']}")
        print(f"         -> {hp['recommendation']}")
    print(f"\nStale entries (>{STALE_DAYS}d idle)")
    for se in payload["stale_entries"]:
        print(f"  {se['days_idle']:>4}d  {se['signature']}")
