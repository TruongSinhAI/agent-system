#!/usr/bin/env python3
"""kb-seed — mine a task log for recurring patterns and propose knowledge entries.

Usage:
    kb-seed --window 7d --min-count 3 --dry-run
    kb-seed --window 30d --min-count 5 --apply --kb ./knowledge.jsonl

Reads a JSONL task log (one task per line), clusters tasks by a normalized
signature, and emits candidate knowledge entries. In --dry-run mode the
candidates are written to stdout as JSONL and a summary table is printed;
with --apply the same candidates are appended to the knowledge base.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Iterator

DEFAULT_LOG = os.environ.get("KB_TASK_LOG", "tasks.jsonl")
DEFAULT_KB = os.environ.get("KB_STORE", "knowledge.jsonl")

# --------------------------------------------------------------------------
# Signature normalisation
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\b([0-9a-fA-F]{8,}|[0-9]+(?:\.[0-9]+)?|\d{1,3}(?:,\d{3})+)\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}|[A-Za-z]:\\[\w\\. \-]+")
_QUOTED_RE = re.compile(r"(['\"])(.*?)\1")
_STOP = {"the", "a", "an", "to", "for", "and", "or", "of", "on", "in", "is", "was"}


def normalize(text: str) -> str:
    """Reduce free text to a stable cluster signature."""
    s = text.lower().strip()
    s = _UUID_RE.sub("<id>", s)
    s = _PATH_RE.sub("<path>", s)
    s = _QUOTED_RE.sub(lambda m: f"{m.group(1)}<str>{m.group(1)}", s)
    s = _TOKEN_RE.sub("<n>", s)
    s = re.sub(r"\s+", " ", s)
    words = [w for w in s.split(" ") if w not in _STOP]
    return " ".join(words)[:160]


def signature(task: dict) -> str:
    """Cluster key: normalised action verb + normalised target."""
    action = (task.get("action") or task.get("verb") or "").strip().lower()
    target = task.get("target") or task.get("object") or task.get("summary") or ""
    return f"{action or 'unknown'}::{normalize(target)}"


# --------------------------------------------------------------------------
# Log scanning
# --------------------------------------------------------------------------

def parse_window(spec: str) -> timedelta:
    m = re.fullmatch(r"(\d+)([mhdw])", spec.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError(
            f"bad window {spec!r}; use e.g. 30m, 7d, 2w, 12h")
    n, unit = int(m.group(1)), m.group(2)
    return timedelta(**{"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[unit] * 1) \
        if False else timedelta(**{{"m": "minutes", "h": "hours",
                                   "d": "days", "w": "weeks"}[unit]}=n)


def iter_tasks(path: str, since: datetime | None) -> Iterator[dict]:
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                task = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"warn: {path}:{lineno}: {exc}", file=sys.stderr)
                continue
            ts = task.get("ts") or task.get("timestamp")
            if since and ts:
                try:
                    when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                except ValueError:
                    pass
                else:
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    if when < since:
                        continue
            yield task


# --------------------------------------------------------------------------
# Clustering
# --------------------------------------------------------------------------

@dataclass
class Cluster:
    signature: str
    pattern: str
    actions: Counter = field(default_factory=Counter)
    outcomes: Counter = field(default_factory=Counter)
    examples: list = field(default_factory=list)

    @property
    def support(self) -> int:
        return sum(self.outcomes.values())

    @property
    def modal_action(self) -> str:
        return self.actions.most_common(1)[0][0] if self.actions else "unknown"

    @property
    def success_rate(self) -> float:
        total = self.support
        return (self.outcomes.get("success", 0) / total) if total else 0.0

    def proposed_entry(self) -> dict:
        return {
            "kind": "pattern",
            "signature": self.signature,
            "pattern": self.pattern,
            "action": self.modal_action,
            "support": self.support,
            "success_rate": round(self.success_rate, 3),
            "examples": self.examples[:3],
        }


def cluster(tasks: Iterable[dict]) -> list[Cluster]:
    buckets: dict[str, Cluster] = {}
    for task in tasks:
        sig = signature(task)
        cl = buckets.get(sig)
        if cl is None:
            cl = buckets[sig] = Cluster(signature=sig, pattern=sig.replace("::", " "))
        cl.actions[(task.get("action") or "unknown").lower()] += 1
        cl.outcomes[(task.get("result") or task.get("status") or "unknown").lower()] += 1
        if len(cl.examples) < 5:
            cl.examples.append(task.get("summary") or task.get("target") or sig)
    return sorted(buckets.values(), key=lambda c: -c.support)


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def emit_jsonl(clusters: list[Cluster], min_count: int, stream) -> int:
    n = 0
    for cl in clusters:
        if cl.support < min_count:
            continue
        stream.write(json.dumps(cl.proposed_entry(), sort_keys=True) + "\n")
        n += 1
    return n


def print_table(clusters: list[Cluster], min_count: int) -> None:
    rows = [c for c in clusters if c.support >= min_count]
    head = ("pattern", "occurrences", "success rate", "proposed entry")
    body = [(c.pattern[:44], str(c.support), f"{c.success_rate:6.1%}",
             f"{c.modal_action} -> {c.pattern[:24]}") for c in rows]
    widths = [max(len(head[i]), *(len(r[i]) for r in body)) if body else len(head[i])
              for i in range(4)]
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(head))
    print(line)
    print("  ".join("-" * w for w in widths))
    for r in body:
        print("  ".join(r[i].ljust(widths[i]) for i in range(4)))
    if not body:
        print(f"(no patterns with >= {min_count} occurrences)")


def main(argv: list[str] | None = None) -> int:
   