"""kb CLI — entry point.

Subcommands: add, list, show, search, prune, harvest.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Tuple

BASE_JSONL = Path("knowledge/base.jsonl")
TASK_LOG_STORE = Path("state/task_log.jsonl")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _write_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True, default=str) + "\n")


def _parse_since(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


# ---------------------------------------------------------------------------
# harvest
# ---------------------------------------------------------------------------
@dataclass
class HarvestReport:
    added: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    deduped: List[str] = field(default_factory=list)
    skipped: List[Tuple[str, int]] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"harvest: {len(self.added)} added, "
            f"{len(self.updated)} updated, "
            f"{len(self.deduped)} deduped, "
            f"{len(self.skipped)} below threshold"
        ]
        for sig in self.added:
            lines.append(f"  + {sig}")
        for sig in self.updated:
            lines.append(f"  ~ {sig}")
        for sig in self.deduped:
            lines.append(f"  = {sig}")
        for sig, count in self.skipped:
            lines.append(f"  - {sig} (seen {count}x, below min-count)")
        return "\n".join(lines)


def harvest(
    days: int = 7,
    min_count: int = 3,
    dry_run: bool = False,
    base_path: Path = BASE_JSONL,
    log_path: Path = TASK_LOG_STORE,
) -> HarvestReport:
    """Read the task log, group by task_signature, emit repeatable patterns."""
    report = HarvestReport()
    since = _parse_since(days)

    entries = _read_jsonl(log_path)
    grouped: Dict[str, List[str]] = defaultdict(list)
    for row in entries:
        if row.get("status") != "success":
            continue
        ts = row.get("timestamp")
        if ts:
            try:
                when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if when < since:
                    continue
            except ValueError:
                pass
        sig = row.get("task_signature")
        if not sig:
            continue
        grouped[sig].append(str(row.get("trace_id", "")))

    existing = {r.get("task_signature"): r for r in _read_jsonl(base_path) if r.get("task_signature")}
    merged = dict(existing)

    for sig, trace_ids in sorted(grouped.items()):
        if len(trace_ids) < min_count:
            report.skipped.append((sig, len(trace_ids)))
            continue
        entry = {
            "task_signature": sig,
            "count": len(trace_ids),
            "provenance": {"source": "auto-harvest", "trace_ids": trace_ids},
            "harvested_at": datetime.now(timezone.utc).isoformat(),
        }
        if sig not in existing:
            report.added.append(sig)
        else:
            prev = existing[sig].get("provenance", {})
            if prev.get("source") == "auto-harvest" and set(prev.get("trace_ids", [])) >= set(trace_ids):
                report.deduped.append(sig)
                continue
            report.updated.append(sig)
        merged[sig] = entry

    if not dry_run:
        _write_jsonl(base_path, merged.values())

    return report


def _harvest_cron() -> None:
    report = harvest()
    print(report.summary())


# ---------------------------------------------------------------------------
# other subcommands (stubs preserved from prior CLI surface)
# ---------------------------------------------------------------------------
def cmd_add(args: argparse.Namespace) -> int:
    rows = _read_jsonl(BASE_JSONL)
    rows.append({"task_signature": args.signature, "text": args.text})
    _write_jsonl(BASE_JSONL, rows)
    print(f"added {args.signature}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    for row in _read_jsonl(BASE_JSONL):
        print(row.get("task_signature"))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    for row in _read_jsonl(BASE_JSONL):
        if row.get("task_signature") == args.signature:
            print(json.dumps(row, indent=2, sort_keys=True))
            return 0
    print("not found", file=sys.stderr)
    return 1


def cmd_search(args: argparse.Namespace) -> int:
    needle = args.query.lower()
    for row in _read_jsonl(BASE_JSONL):
        if needle in json.dumps(row).lower():
            print(json.dumps(row, sort_keys=True))
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    rows = [r for r in _read_jsonl(BASE_JSONL) if r.get("count", 1) > args.max_count]
    _write_jsonl(BASE_JSONL, rows)
    print(f"pruned to {len(rows)}")
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="kb")
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("add", help="add a knowledge entry")
    a.add_argument("--signature", required=True)
    a.add_argument("--text", required=True)
    a.set_defaults(func=cmd_add)

    l = sub.add_parser("list", help="list signatures")
    l.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="show one entry")
    s.add_argument("signature")
    s.set_defaults(func=cmd_show)

    se = sub.add_parser("search", help="search entries")
    se.add_argument("query")
    se.set_defaults(func=cmd_search)

    pr = sub.add_parser("prune", help="prune entries")
    pr.add_argument("--max-count", type=int, default=10)
    pr.set_defaults(func=cmd_prune)

    h = sub.add_parser("harvest", help="auto-harvest repeatable task patterns")
    h.add_argument("--days", type=int, default=7, help="lookback window in days")
    h.add_argument("--min-count", type=int, default=3, help="minimum occurrences to emit")
    h.add_argument("--dry-run", action="store_true", help="report without writing")
    h.add_argument("--cron", action="store_true", help="nightly mode: harvest and exit")
    h.set_defaults(func=lambda args: (_harvest_cron(), 0)[1] if args.cron else _run_harvest(args))
    return p


def _run_harvest(args: argparse.Namespace) -> int:
    report = harvest(days=args.days, min_count=args.min_count, dry_run=args.dry_run)
    print(report.summary())
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
