#!/usr/bin/env python3
"""kb — knowledge-base CLI.

Commands
--------
  kb promote [--min-confidence 0.8] [--tag X] [--dry-run]
      Scan candidate entries in knowledge/base.jsonl, cluster them by
      task_type + inputs_hash similarity, and promote clusters that have
      3+ occurrences and an average confidence >= threshold into
      knowledge/rules.md as executable guidance lines of the form:

          When <trigger>: do <approach> (n=<count>, conf=<avg>)

  kb demote <id>
      Retire an entry (or a previously promoted rule) by id.

  kb stats
      Print entry counts, promotion rate, and top tags.

`kb promote` is wired into the nightly cron (see install_cron / CRON_LINE)
so promotion is automatic, not manual.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Iterable

ROOT = Path(os.environ.get("KB_ROOT", Path(__file__).resolve().parent))
KB_DIR = ROOT / "knowledge"
BASE_JSONL = KB_DIR / "base.jsonl"
RULES_MD = KB_DIR / "rules.md"
STATE_JSON = KB_DIR / ".kb_state.json"

MIN_CLUSTER_SIZE = 3
DEFAULT_MIN_CONFIDENCE = 0.8
SIMILARITY_THRESHOLD = 0.85  # inputs_hash similarity required to co-cluster

RULE_RE = re.compile(
    r"^- When (?P<trigger>.+?): do (?P<approach>.+?) "
    r"\(n=(?P<n>\d+), conf=(?P<conf>[\d.]+)\)\s*$"
)


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #
def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"kb: skipping {path}:{lineno}: {exc}", file=sys.stderr)
                continue
            rec.setdefault("id", f"e{lineno:06d}")
            out.append(rec)
    return out


def write_jsonl(path: Path, records: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    tmp.replace(path)


def read_rules(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [ln.rstrip("\n") for ln in path.read_text(encoding="utf-8").splitlines()]


def write_rules(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "# Executable rules",
        "<!-- generated/appended by `kb promote`; do not hand-edit lines -->",
        "",
    ]
    body = [ln for ln in lines if ln.strip()]
    path.write_text("\n".join(header + body) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# clustering
# --------------------------------------------------------------------------- #
def _hash_parts(inputs_hash: str) -> set[str]:
    return {p for p in re.split(r"[^0-9a-zA-Z]+", str(inputs_hash or "")) if p}


def similarity(a: str, b: str) -> float:
    """Jaccard-style similarity over inputs_hash tokens (exact match == 1.0)."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    pa, pb = _hash_parts(a), _hash_parts(b)
    if not pa or not pb:
        return 0.0
    return len(pa & pb) / len(pa | pb)


def cluster(entries: list[dict]) -> dict[tuple[str, str], list[dict]]:
    """Group candidate entries by task_type, then by inputs_hash similarity."""
    by_task: dict[str, list[dict]] = defaultdict(list)
    for e in entries:
        if e.get("status", "candidate") != "candidate":
            continue
        by_task[str(e.get("task_type", "unknown"))].append(e)

    clusters: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for task, items in by_task.items():
        for e in items:
            key = str(e.get("inputs_hash", ""))
            placed = False
            for existing in list(clusters):
                if existing[0] != task:
                    continue
                if similarity(key, existing[1]) >= SIMILARITY_THRESHOLD:
                    clusters[existing].append(e)
                    placed = True
                    break
            if not placed:
                clusters[(task, key)].append(e)
    return clusters


def confidence_of(cluster_items: list[dict]) -> float:
    vals = [float(e.get("confidence", 0.0)) for e in cluster_items]
    return sum(vals) / len(vals) if vals else 0.0


def guidance_line(trigger: str, approach: str, n: int, conf: float) -> str:
    return f"When {trigger}: do {approach} (n={n}, conf={conf:.2f})"


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_promote(args) -> int:
    entries = read_jsonl(BASE_JSONL)
    clusters = cluster(entries)

    promoteable = []
    for (task, _ihash), items in sorted(clusters.items()):
        if len(items) < MIN_CLUSTER_SIZE:
            continue
        conf = confidence_of(items)
        if conf < args.min_confidence:
            continue
        if args.tag:
            tags = set()
            for e in items:
                tags.update(e.get("tags", []))
            if args.tag not in tags:
                continue
        promoteable.append((task, items, conf))

    if not promoteable:
        print("kb promote: no clusters met the threshold "
              f"(min_confidence={args.min_confidence}, min_n={MIN_CLUSTER_SIZE}).")
        return 0

    existing = set(read_rules(RULES_MD))
    new_lines, promoted_ids = [], []
    for task, items, conf in promoteable:
        trigger = items[0].get("trigger") or task
        approach = items[0].get("approach") or task
        line = guidance_line(str(trigger), str(approach), len(items), conf)
        if line in existing:
            continue
        new_lines.append(line)
        promoted_ids.extend(e["id"] for e in items)

    if args.dry_run:
        print(f"kb promote: dry run — {len(new_lines)} rule(s) would be added:")
        for ln in new_lines:
            print(f"  + {ln}")
        return 0

    if not new_lines:
        print("kb promote: all qualifying rules already present.")
        return 0

    write_rules(RULES_MD, read_rules(RULES_MD) + new_lines)

    promoted = set(promoted_ids)
    for e in entries:
        if e["id"] in promoted:
            e["status"] = "promoted"
            e["promoted_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    write_jsonl(BASE_JSONL, entries)

    print(f"kb promote: added {len(new_lines)} rule(s) to {RULES_MD} "
          f"from {len(promoted)} entr(ies).")
    return 0


def cmd_demote(args) -> int:
    entries = read_jsonl(BASE_JSONL)
    hit = [e for