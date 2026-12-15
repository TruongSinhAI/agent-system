#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with four actions:

  kb seed --from-traces [--days 7] [--json]
                                        backfill the knowledge base from the
                                        last 7 days of traces using
                                        ``auto_ingest``; only traces with a
                                        finished status are considered.
  kb stats [--json]                     print entry count, coverage by
                                        task_type, the top 10 reused patterns
                                        and stale entries (>30d untouched).
  kb prune [--stale-days 30] [--json]   archive and drop entries untouched for
                                        longer than the window.
  kb export --format jsonl|md [--out P] [--json]
                                        serialise the live index to JSONL or
                                        Markdown for sharing or re-import.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Alongside it

``kb`` also exposes a small authoring and delivery surface that sits on top of
the same index:

  kb add <text> [--tags a,b] [--kind K] [--json]
                                        write
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_INDEX_PATH = Path("data/knowledge/index.json")
DEFAULT_ARCHIVE_PATH = Path("data/knowledge/archive.json")
DEFAULT_STALE_DAYS = 30
DEFAULT_SEED_DAYS = 7


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_days(value: str) -> int:
    try:
        return max(0, int(value))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}")


def _index_path() -> Path:
    import os

    return Path(os.environ.get("KB_INDEX_PATH", DEFAULT_INDEX_PATH))


def _load_index(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    path = path or _index_path()
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


def _save_index(entries: List[Dict[str, Any]], path: Optional[Path] = None) -> None:
    path = path or _index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2, sort_keys=True), encoding="utf-8")


def _age_days(entry: Dict[str, Any]) -> float:
    raw = entry.get("last_used_at") or entry.get("created_at")
    if not raw:
        return float("inf")
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (_now() - ts).total_seconds() / 86400.0


def cmd_seed(args: argparse.Namespace) -> int:
    from src.traces.auto_ingest import auto_ingest

    days = args.days
    cutoff = _now() - timedelta(days=days)
    added = auto_ingest(since=cutoff, dry_run=args.dry_run)
    payload = {"days": days, "since": cutoff.isoformat(), "added": added}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"seeded {added} entries from the last {days} day(s) of traces")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    entries = _load_index()
    by_type: Dict[str, int] = {}
    for e in entries:
        key = e.get("task_type") or "unknown"
        by_type[key] = by_type.get(key, 0) + 1
    top = sorted(entries, key=lambda e: e.get("reuse_count", 0), reverse=True)[:10]
    stale = [e for e in entries if _age_days(e) > DEFAULT_STALE_DAYS]
    if args.json:
        print(
            json.dumps(
                {
                    "count": len(entries),
                    "coverage_by_task_type": by_type,
                    "top_reused": [
                        {"id": e.get("id"), "reuse_count": e.get("reuse_count", 0)}
                        for e in top
                    ],
                    "stale": len(stale),
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"entries: {len(entries)}")
        for k, v in sorted(by_type.items()):
            print(f"  {k}: {v}")
        print("top reused:")
        for e in top:
            print(f"  {e.get('id')} x{e.get('reuse_count', 0)}")
        print(f"stale (>{DEFAULT_STALE_DAYS}d untouched): {len(stale)}")
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    entries = _load_index()
    keep, dropped = [], []
    for e in entries:
        (dropped if _age_days(e) > args.stale_days else keep).append(e)
    if not args.dry_run and dropped:
        archive = DEFAULT_ARCHIVE_PATH
        archive.parent.mkdir(parents=True, exist_ok=True)
        existing = json.loads(archive.read_text()) if archive.exists() else []
        archive.write_text(json.dumps(existing + dropped, indent=2), encoding="utf-8")
        _save_index(keep)
    if args.json:
        print(json.dumps({"stale_days": args.stale_days, "pruned": len(dropped)}, indent=2))
    else:
        print(f"pruned {len(dropped)} entries older than {args.stale_days}d")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    entries = _load_index()
    if args.format == "jsonl":
        text = "\n".join(json.dumps(e, sort_keys=True) for e in entries)
    else:
        text = "\n\n".join(f"## {e.get('title', e.get('id'))}\n\n{e.get('body', '')}" for e in entries)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    if args.json:
        print(json.dumps({"format": args.format, "entries": len(entries)}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="kb", description="knowledge-base CLI")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("seed", help="backfill the KB from recent traces")
    s.add_argument("--from-traces", action="store_true", required=True)
    s.add_argument("--days", type=_parse_days, default=DEFAULT_SEED_DAYS)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_seed)

    s = sub.add_parser("stats", help="entry count, coverage, top reused, stale")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("prune", help="archive stale entries")
    s.add_argument("--stale-days", type=_parse_days, default=DEFAULT_STALE_DAYS)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_prune)

    s = sub.add_parser("export", help="serialise the live index")
    s.add_argument("--format", choices=["jsonl", "md"], required=True)
    s.add_argument("--out")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=