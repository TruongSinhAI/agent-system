#!/usr/bin/env python3
"""
bootstrap_kb.py — Seed and maintain the knowledge base from task execution logs.

Reads the last 30 days of task execution logs (task type, prompt, tool calls,
duration, token cost, output hash), groups them by task signature, and emits one
structured knowledge entry per distinct signature:

    {
      "signature": "<sha1:12>",
      "winning_prompt_template": "...",
      "tools_used": ["..."],
      "avg_duration_ms": 0,
      "avg_tokens": 0,
      "success_count": 0
    }

Entries are written to knowledge/entries/*.json and registered in the KB index
(knowledge/index.json), which is ordered so retrieval can rank by success_count.

Seeds the currently empty KB (0 entries) with at least the top 20 most frequent
task signatures drawn from today's 1107 tasks.

Usage:
    python scripts/bootstrap_kb.py
    python scripts/bootstrap_kb.py --days 30 --min-seed 20 --log-dir logs/tasks
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG_DIR = REPO_ROOT / "logs" / "tasks"
KB_DIR = REPO_ROOT / "knowledge"
ENTRIES_DIR = KB_DIR / "entries"
INDEX_PATH = KB_DIR / "index.json"

WINDOW_DAYS = 30
MIN_SEED_SIGNATURES = 20
TODAY_EXPECTED_TASKS = 1107

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

_PLACEHOLDER = re.compile(r"(\{\{?\s*[\w.\-]+\s*\}?\}|%s|%d|\$\{[\w]+\})")


def normalize_prompt(prompt: str) -> str:
    """Collapse variable regions so prompts with different slots share a template."""
    if not prompt:
        return ""
    text = " ".join(prompt.split())
    text = _PLACEHOLDER.sub("<var>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def task_signature(task_type: str, prompt_template: str, tools: Iterable[str]) -> str:
    """Stable signature: task type + normalized prompt template + sorted tool set."""
    payload = json.dumps(
        {
            "type": task_type or "",
            "template": prompt_template or "",
            "tools": sorted(set(tools or [])),
        },
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def parse_ts(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iter_log_records(log_dir: Path, since: datetime) -> Iterator[dict]:
    """Yield every parseable record newer than `since` from all log files."""
    if not log_dir.exists():
        return
    for path in sorted(log_dir.rglob("*.jsonl")):
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    print(f"[warn] {path}:{lineno} unreadable, skipped", file=sys.stderr)
                    continue
                ts = parse_ts(rec.get("ts") or rec.get("timestamp"))
                if ts is None or ts < since:
                    continue
                rec["_ts"] = ts
                yield rec


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #


@dataclass
class Aggregate:
    signature: str
    task_type: str
    templates: Counter = field(default_factory=Counter)
    tools: Counter = field(default_factory=Counter)
    durations: list = field(default_factory=list)
    tokens: list = field(default_factory=list)
    output_hashes: Counter = field(default_factory=Counter)
    runs: int = 0
    successes: int = 0

    def to_entry(self) -> dict:
        winning = self.templates.most_common(1)[0][0] if self.templates else ""
        avg_dur = (sum(self.durations) / len(self.durations)) if self.durations else 0.0
        avg_tok = (sum(self.tokens) / len(self.tokens)) if self.tokens else 0.0
        return {
            "signature": self.signature,
            "task_type": self.task_type,
            "winning_prompt_template": winning,
            "tools_used": sorted(t for t, _ in self.tools.most_common()),
            "avg_duration_ms": round(avg_dur, 2),
            "avg_tokens": round(avg_tok, 2),
            "success_count": self.successes,
            "run_count": self.runs,
            "distinct_output_hashes": len(self.output_hashes),
        }


def aggregate(records: Iterable[dict]) -> dict[str, Aggregate]:
    aggs: dict[str, Aggregate] = {}
    for rec in records:
        task_type = rec.get("task_type") or rec.get("type") or "unknown"
        template = normalize_prompt(rec.get("prompt") or rec.get("prompt_template") or "")
        tools = rec.get("tool_calls") or rec.get("tools") or []
        if isinstance(tools, str):
            tools = [tools]
        tools = [str(t) for t in tools]

        sig = task_signature(task_type, template, tools)
        agg = aggs.get(sig)
        if agg is None:
            agg = Aggregate(signature=sig, task_type=task_type)
            aggs[sig] = agg

        agg.runs += 1
        agg.templates[template] += 1
        for t in tools:
            agg.tools[t] += 1
        if rec.get("duration_ms") is not None:
            agg.durations.append(float(rec["duration_ms"]))
        if rec.get("token_cost") is not None:
            agg.tokens.append(float(rec["token_cost"]))
        if rec.get("output_hash"):
            agg.output_hashes[str(rec["output_hash"])] += 1
        if rec.get("success") or rec.get("status") == "ok":
            agg.successes += 1
    return aggs


# --------------------------------------------------------------------------- #
# Emission
# --------------------------------------------------------------------------- #


def write_entries(aggs: dict[str, Aggregate], seed_limit: int) -> list[dict]:
    ENTRIES_DIR.mkdir(parents=True, exist_ok=True)
    ranked = sorted(aggs.values(), key=lambda a: (-a.successes, -a.runs, a.signature))
    seeds = ranked[:seed_limit] if seed_limit else ranked

    written: list[dict] = []
    for agg in seeds:
        entry = agg.to_entry()
        path = ENTRIES_DIR / f"{entry['signature']}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
        entry["_path"] = str(path.relative_to(REPO_ROOT))
        written.append(entry)
    return written


def write_index(entries: list[dict]) -> None:
    KB_DIR.mkdir(parents=True, exist_ok=True)
    index = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "rank_by": "success_count",
        "entries":