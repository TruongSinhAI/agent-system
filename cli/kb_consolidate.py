```python
#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

Subcommands
----------
consolidate   Cluster staged observations into candidate rules, promote them,
              and prune stale entries.

Exit codes
----------
0  candidate rules were found (and, with --dry-run, printed)
1  no candidates found -- safe for cron, no false alarms
2  usage / I/O error
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

STAGING_PATH = Path("data/kb/staging.jsonl")
ENTRIES_DIR = Path("knowledge/entries")

DEFAULT_MIN_OCCURRENCES = 3
DEFAULT_PRUNE_STALE_DAYS = 90


# --------------------------------------------------------------------------
# staging
# --------------------------------------------------------------------------
@dataclass
class Observation:
    task_type: str
    signature: str
    field: str
    rule: str
    seen: int = 1
    last_hit: Optional[datetime] = None
    examples: List[str] = field(default_factory=list)

    @classmethod
    def from_json(cls, raw: dict) -> "Observation":
        ts = raw.get("ts") or raw.get("last_hit")
        last_hit = None
        if ts:
            try:
                last_hit = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            except ValueError:
                last_hit = None
        return cls(
            task_type=str(raw.get("task_type", "unknown")),
            signature=str(raw.get("signature") or raw.get("task_signature") or "default"),
            field=str(raw.get("field", "")),
            rule=str(raw.get("rule", "")),
            seen=int(raw.get("seen", 1) or 1),
            last_hit=last_hit,
            examples=list(raw.get("examples", []) or []),
        )


def read_staging(path: Path) -> List[Observation]:
    if not path.exists():
        return []
    out: List[Observation] = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(Observation.from_json(json.loads(line)))
            except json.JSONDecodeError as exc:
                print(f"kb: skipping malformed staging line {lineno}: {exc}", file=sys.stderr)
    return out


# --------------------------------------------------------------------------
# clustering
# --------------------------------------------------------------------------
def cluster(observations: Iterable[Observation]) -> Dict[str, Observation]:
    """Cluster observations by task signature, merging field/rule votes."""
    clusters: Dict[str, Observation] = {}
    for obs in observations:
        key = f"{obs.task_type}:{obs.signature}"
        cur = clusters.get(key)
        if cur is None:
            clusters[key] = obs
            continue
        cur.seen += obs.seen
        cur.examples.extend(obs.examples)
        if obs.last_hit and (cur.last_hit is None or obs.last_hit > cur.last_hit):
            cur.last_hit = obs.last_hit
        if obs.rule and obs.rule not in cur.rule:
            cur.rule = f"{cur.rule}; {obs.rule}" if cur.rule else obs.rule
    return clusters


def candidate_lines(clusters: Dict[str, Observation], min_occurrences: int) -> List[str]:
    lines = []
    for key, obs in sorted(clusters.items()):
        if obs.seen < min_occurrences:
            continue
        total = max(obs.seen, 1)
        suffix = f" (field={obs.field})" if obs.field else ""
        lines.append(
            f"task_type={obs.task_type}: {obs.rule or 'no rule text'}{suffix}, "
            f"seen {obs.seen}/{total} times"
        )
    return lines


# --------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------
def write_entries(clusters: Dict[str, Observation], min_occurrences: int) -> int:
    ENTRIES_DIR.mkdir(parents=True, exist_ok=True)
    written = 0
    for key, obs in clusters.items():
        if obs.seen < min_occurrences:
            continue
        slug = key.replace(":", "-").replace("/", "-")
        payload = {
            "task_type": obs.task_type,
            "signature": obs.signature,
            "field": obs.field,
            "rule": obs.rule,
            "seen": obs.seen,
            "promoted_at": datetime.now(timezone.utc).isoformat(),
        }
        (ENTRIES_DIR / f"{slug}.json").write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        written += 1
    return written


def prune_stale(entries_dir: Path, days: int) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    removed = 0
    for path in entries_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        last = data.get("last_hit") or data.get("promoted_at")
        if not last:
            continue
        try:
            when = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when < cutoff:
            path.unlink()
            removed += 1
    return removed


# --------------------------------------------------------------------------
# command
# --------------------------------------------------------------------------
def cmd_consolidate(args: argparse.Namespace) -> int:
    observations = read_staging(STAGING_PATH)
    clusters = cluster(observations)
    lines = candidate_lines(clusters, args.min_occurrences)

    if not lines:
        print("kb consolidate: no candidate rules found", file=sys.stderr)
        return 1

    print(f"kb consolidate: {len(lines)} candidate rule(s)")
    for line in lines:
        print(f"  {line}")

    if args.dry_run:
        print("kb consolidate: dry run, nothing written")
        return 0

    if args.promote:
        written = write_entries(clusters, args.min_occurrences)
        print(f"kb consolidate: promoted {written} rule(s) to {ENTRIES_DIR}")

    pruned = prune_stale(ENTRIES_DIR, args.prune_stale_days)
    if pruned:
        print(f"kb consolidate: pruned {pruned} stale entr(ies) "
              f"not hit in {args.prune_stale_days} days")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kb", description="knowledge-base CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    cons = sub.add_parser("consolidate", help="cluster staged observations into rules")
    cons.add_argument("--min-occurrences", type=int, default=DEFAULT_MIN_OCCURRENCES,
                      help=f"minimum observations before a rule is a candidate "
                           f"(default {DEFAULT_MIN_OCCURRENCES})")
    cons.add_argument("--dry-run", action="store_true",
                      help="print candidate diff without writing")
    cons.add_argument("--promote", action="store_true",
                      help="write promoted rules to knowledge/entries/*.json")
    cons.add_argument("--prune-stale-days", type=int, default=DEFAULT_PRUNE_STALE_DAYS,
                      help=f"drop entries not hit in N days (default {DEFAULT_PRUNE_STALE_DAYS})")
    cons.set_defaults(func=cmd_consolidate)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except OSError as exc:
        print(f"kb: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
```