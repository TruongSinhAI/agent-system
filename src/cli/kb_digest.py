#!/usr/bin/env python3
"""kb — knowledge-base CLI.

Commands
--------
  kb digest [--min-seen 3] [--window 7d] [--apply]
      Cluster knowledge entries by `task_signature`. For every signature seen
      at least `--min-seen` times inside `--window`, distil a reusable rule of
      the form:

          For <intent>, use <tool sequence> (avg <duration>ms, <tokens> tokens,
          <success_rate>)

      Candidates are written to `knowledge/candidates.md` and a unified diff is
      printed for human approval. With `--apply`, candidates marked
      `[approved]` are promoted into `knowledge/rules.yaml`, each carrying a
      provenance pointer back to the source entry IDs.

  kb stats
      Print entry count, the top-20 signatures by frequency, and digest
      coverage (the percentage of daily tasks matched by an existing rule).
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

KB_HOME = Path(os.environ.get("KB_HOME", Path.cwd()))
KNOWLEDGE_DIR = KB_HOME / "knowledge"
ENTRIES_PATH = KNOWLEDGE_DIR / "entries.jsonl"
CANDIDATES_PATH = KNOWLEDGE_DIR / "candidates.md"
RULES_PATH = KNOWLEDGE_DIR / "rules.yaml"

WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhdw])?\s*$", re.IGNORECASE)
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def parse_window(text: str) -> timedelta:
    m = WINDOW_RE.match(text or "")
    if not m:
        raise argparse.ArgumentTypeError(f"bad window: {text!r} (try 7d, 24h, 30m)")
    n, unit = int(m.group(1)), (m.group(2) or "d").lower()
    return timedelta(seconds=n * UNIT_SECONDS[unit])


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def pct(n: float) -> str:
    return f"{100.0 * n:.0f}%"


def load_entries(path: Path = ENTRIES_PATH) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"kb: skipping {path}:{lineno}: {exc}", file=sys.stderr)
                continue
            rec["_line"] = lineno
            out.append(rec)
    return out


def signature_of(entry: dict) -> str:
    sig = entry.get("task_signature") or entry.get("signature")
    if sig:
        return str(sig)
    tools = entry.get("tool_sequence") or entry.get("tools") or []
    intent = entry.get("intent") or entry.get("task") or "?"
    if isinstance(tools, str):
        tools = [t.strip() for t in tools.split("->")]
    return f"{intent}|{'->'.join(tools)}"


# --------------------------------------------------------------------------- #
# clustering + distillation
# --------------------------------------------------------------------------- #
@dataclass
class Cluster:
    signature: str
    intents: Counter = field(default_factory=Counter)
    durations: list[int] = field(default_factory=list)
    tokens: list[int] = field(default_factory=list)
    outcomes: list[bool] = field(default_factory=list)
    sequences: Counter = field(default_factory=Counter)
    entry_ids: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.entry_ids)

    @property
    def intent(self) -> str:
        return self.intents.most_common(1)[0][0] if self.intents else "?"

    @property
    def tool_sequence(self) -> str:
        return self.sequences.most_common(1)[0][0] if self.sequences else "?"

    @property
    def avg_duration_ms(self) -> int:
        return int(sum(self.durations) / len(self.durations)) if self.durations else 0

    @property
    def avg_tokens(self) -> int:
        return int(sum(self.tokens) / len(self.tokens)) if self.tokens else 0

    @property
    def success_rate(self) -> float:
        return sum(self.outcomes) / len(self.outcomes) if self.outcomes else 0.0

    def rule_text(self) -> str:
        return (
            f"For {self.intent}, use {self.tool_sequence} "
            f"(avg {self.avg_duration_ms}ms, {self.avg_tokens} tokens, "
            f"{pct(self.success_rate)})"
        )


def cluster(entries: Iterable[dict], since: datetime) -> dict[str, Cluster]:
    clusters: dict[str, Cluster] = {}
    for e in entries:
        ts = parse_ts(e.get("ts") or e.get("timestamp") or e.get("created_at"))
        if ts and ts < since:
            continue
        sig = signature_of(e)
        c = clusters.setdefault(sig, Cluster(signature=sig))
        c.intents[e.get("intent") or e.get("task") or "?"] += 1
        tools = e.get("tool_sequence") or e.get("tools") or []
        if isinstance(tools, str):
            tools = [t.strip() for t in tools.split("->")]
        if tools:
            c.sequences["->".join(tools)] += 1
        if e.get("duration_ms") is not None:
            c.durations.append(int(e["duration_ms"]))
        if e.get("tokens") is not None:
            c.tokens.append(int(e["tokens"]))
        if "success" in e:
            c.outcomes.append(bool(e["success"]))
        elif "outcome" in e:
            c.outcomes.append(str(e["outcome"]).lower() in {"ok", "success", "pass"})
        c.entry_ids.append(str(e.get("id") or f"L{e.get('_line')}"))
    return clusters


# --------------------------------------------------------------------------- #
# candidates.md
# --------------------------------------------------------------------------- #
def render_candidates(clusters: dict[str, Cluster], min_seen: int,
                      window: timedelta, stamp: datetime) -> str:
    hot = sorted((c for c in clusters.values() if c.count >= min_seen),
                 key=lambda c: (-c.count, c.signature))
    lines = [
        "# Knowledge candidates",
        "",
        f"_Generated {stamp.isoformat(timespec='seconds')} — "
        f"signatures seen ≥{min_seen}× in the last {window.days or window}._",
        "",
        "Mark a candidate `[approved]` (or `[rejected]`) and run "
        "`kb digest --apply` to promote it into `knowledge/rules.yaml`.",
        "",
    ]
    for i, c in enumerate(hot, 1):
        state = "approved" if c.success_rate >= 0.8 else "candidate"
       