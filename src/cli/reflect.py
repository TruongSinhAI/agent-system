"""CLI entry point for kb.

Includes the `kb harvest` subcommand, which clusters recent captured entries by
task_signature, selects clusters with n >= 5, and emits one markdown playbook per
cluster to knowledge/playbooks/<slug>.md.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

PLAYBOOK_DIR = Path("knowledge/playbooks")
MIN_CLUSTER_SIZE = 5
HARVEST_CRON = "0 3 * * * cd {repo} && kb harvest --auto >> .kb/harvest.log 2>&1"


# --------------------------------------------------------------------------- #
# Window parsing
# --------------------------------------------------------------------------- #

def parse_window(spec: str, now: datetime | None = None) -> datetime:
    """Parse a relative window spec such as `7d`, `24h`, `30m` into a cutoff."""
    now = now or datetime.now(timezone.utc)
    spec = spec.strip().lower()
    if not spec:
        raise ValueError("empty window")
    unit = spec[-1]
    try:
        amount = int(spec[:-1])
    except ValueError as exc:
        raise ValueError(f"invalid window: {spec!r}") from exc
    delta = {
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
        "w": timedelta(weeks=amount),
    }.get(unit)
    if delta is None:
        raise ValueError(f"unknown window unit {unit!r} in {spec!r}")
    return now - delta


# --------------------------------------------------------------------------- #
# Clustering
# --------------------------------------------------------------------------- #

@dataclass
class Cluster:
    signature: str
    entries: list[dict] = field(default_factory=list)

    @property
    def size(self) -> int:
        return len(self.entries)

    @property
    def slug(self) -> str:
        return slugify(self.signature)

    def canonical_sequence(self) -> list[str]:
        per_entry = [e.get("tool_sequence", []) for e in self.entries]
        longest = max((len(s) for s in per_entry), default=0)
        seq: list[str] = []
        for i in range(longest):
            votes = defaultdict(int)
            for s in per_entry:
                if i < len(s):
                    votes[s[i]] += 1
            if not votes:
                break
            seq.append(max(votes.items(), key=lambda kv: kv[1])[0])
        return seq

    def median_cost(self) -> float:
        costs = [float(e.get("cost", 0.0)) for e in self.entries]
        return statistics.median(costs) if costs else 0.0

    def observed_variance(self) -> float:
        costs = [float(e.get("cost", 0.0)) for e in self.entries]
        return statistics.pvariance(costs) if len(costs) > 1 else 0.0


def cluster_entries(entries: Iterable[dict]) -> dict[str, Cluster]:
    clusters: dict[str, Cluster] = defaultdict(Cluster)
    for entry in entries:
        sig = entry.get("task_signature")
        if sig:
            clusters[sig].entries.append(entry)
    return clusters


def slugify(text: str) -> str:
    out = []
    for ch in text.lower():
        out.append(ch if ch.isalnum() else "-")
    slug = "".join(out)
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug.strip("-") or "unnamed"


# --------------------------------------------------------------------------- #
# Playbook rendering
# --------------------------------------------------------------------------- #

def render_playbook(cluster: Cluster, window: str) -> str:
    seq = cluster.canonical_sequence()
    seq_md = "\n".join(f"{i}. `{tool}`" for i, tool in enumerate(seq, 1)) or "_none observed_"
    return (
        f"# {cluster.signature}\n\n"
        f"_Harvested from a {window} window; {cluster.size} matching entries._\n\n"
        f"## Trigger pattern\n\n{cluster.signature}\n\n"
        f"## Canonical tool sequence\n\n{seq_md}\n\n"
        f"## Median cost\n\n{cluster.median_cost():.4f}\n\n"
        f"## Observed variance\n\n{cluster.observed_variance():.4f}\n"
    )


def harvest(entries: Iterable[dict], window: str, dry_run: bool,
            out_dir: Path = PLAYBOOK_DIR) -> list[Path]:
    clusters = cluster_entries(entries)
    selected = [c for c in clusters.values() if c.size >= MIN_CLUSTER_SIZE]
    selected.sort(key=lambda c: c.signature)
    written: list[Path] = []
    if dry_run:
        for c in selected:
            print(f"[dry-run] would write {out_dir / (c.slug + '.md')} "
                  f"(n={c.size})")
        return written
    out_dir.mkdir(parents=True, exist_ok=True)
    for c in selected:
        path = out_dir / f"{c.slug}.md"
        path.write_text(render_playbook(c, window), encoding="utf-8")
        written.append(path)
    return written


# --------------------------------------------------------------------------- #
# Subcommand
# --------------------------------------------------------------------------- #

def cmd_harvest(args: argparse.Namespace) -> int:
    entries = load_entries()
    if args.auto and not entries:
        print("harvest: no entries in window; nothing to do")
        return 0
    written = harvest(entries, args.window, args.dry_run)
    if not args.dry_run:
        print(f"harvest: wrote {len(written)} playbook(s)")
    return 0


def load_entries() -> list[dict]:
    raise NotImplementedError("wire to the kb capture store")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kb")
    sub = parser.add_subparsers(dest="command", required=True)

    harvest_p = sub.add_parser("harvest", help="emit playbooks from recent captures")
    harvest_p.add_argument("--window", default="7d",
                           help="relative capture window, e.g. 7d, 24h (default: 7d)")
    harvest_p.add_argument("--dry-run", action="store_true",
                           help="report clusters without writing files")
    harvest_p.add_argument("--auto", action="store_true",
                           help="non-interactive mode used by the nightly cron")
    harvest_p.set_defaults(func=cmd_harvest)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())