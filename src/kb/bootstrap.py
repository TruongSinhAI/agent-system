#!/usr/bin/env python3
"""
kb_bootstrapper.py — daily knowledge-base bootstrapper.

Mines the last 7 days of successful task traces and auto-generates KB entries.

For each successful trace it extracts:
  (a) a normalized task signature  = tool sequence + input-schema hash
  (b) the winning prompt/parameter set
  (c) median duration and token cost
  (d) the output validation result

Entries are written to `knowledge/base.jsonl` with schema:
  {id, signature, task_class, winning_params, avg_latency_ms, avg_tokens,
   confidence, sample_count, first_seen, last_seen}

Deduping is by signature hash: duplicates are MERGED (sample_count incremented,
latency/token aggregates folded in, first_seen/last_seen widened) rather than
appended. Auto-promotion is gated at sample_count >= 3 so single-use flukes
never enter the KB.

Designed to be run from a daily cron:
  17 3 * * *  cd /srv/agent && ./kb_bootstrapper.py >> /var/log/kb_bootstrapper.log 2>&1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

TRACE_DIR = Path(os.environ.get("TRACE_DIR", "traces"))
KB_PATH = Path(os.environ.get("KB_PATH", "knowledge/base.jsonl"))
WINDOW_DAYS = int(os.environ.get("KB_WINDOW_DAYS", "7"))
PROMOTE_AT = int(os.environ.get("KB_PROMOTE_AT", "3"))  # sample_count gate
MIN_CONFIDENCE = float(os.environ.get("KB_MIN_CONFIDENCE", "0.55"))
LOCK_PATH = Path(os.environ.get("KB_LOCK", "/tmp/kb_bootstrapper.lock"))

SCHEMA_VERSION = 1


# --------------------------------------------------------------------------
# Trace record shape (expected)
# --------------------------------------------------------------------------
# {
#   "trace_id": "...",
#   "ts": "2024-05-01T03:11:07Z",
#   "task_class": "web_scrape",
#   "ok": true,
#   "tools": ["http.fetch", "html.parse", "json.extract"],
#   "input_schema": {"url": "str", "limit": "int"},
#   "params": {"prompt": "...", "temperature": 0.2, "timeout_s": 30},
#   "duration_ms": 1840,
#   "tokens": 2211,
#   "validation": {"passed": true, "checks": ["schema", "nonempty"]}
# }


@dataclass
class Aggregate:
    """Mutable accumulator for one signature."""

    signature: str
    task_class: str
    sample_count: int = 0
    latencies: List[int] = field(default_factory=list)
    tokens: List[int] = field(default_factory=list)
    validation_passes: int = 0
    validation_total: int = 0
    param_votes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    first_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_seen: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    # ---- merging -------------------------------------------------------
    def merge(self, rec: Dict[str, Any]) -> None:
        ts = parse_ts(rec.get("ts"))
        if ts < self.first_seen:
            self.first_seen = ts
        if ts > self.last_seen:
            self.last_seen = ts

        self.sample_count += 1
        self.latencies.append(int(rec.get("duration_ms", 0)))
        self.tokens.append(int(rec.get("tokens", 0)))

        v = rec.get("validation") or {}
        self.validation_total += 1
        if v.get("passed"):
            self.validation_passes += 1

        for key, val in (rec.get("params") or {}).items():
            bucket = self.param_votes.setdefault(key, {})
            bucket[json.dumps(val, sort_keys=True, default=str)] = (
                bucket.get(json.dumps(val, sort_keys=True, default=str), 0) + 1
            )

    # ---- emission ------------------------------------------------------
    def winning_params(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key, bucket in self.param_votes.items():
            best = max(bucket.items(), key=lambda kv: kv[1])[0]
            try:
                out[key] = json.loads(best)
            except (ValueError, TypeError):
                out[key] = best
        return out

    def confidence(self) -> float:
        """Blend sample-size saturation with validation pass-rate."""
        n = self.sample_count
        size_factor = min(1.0, n / float(PROMOTE_AT * 4))
        val_factor = (
            self.validation_passes / float(self.validation_total)
            if self.validation_total
            else 0.0
        )
        return round(0.5 * size_factor + 0.5 * val_factor, 4)

    def to_entry(self, entry_id: str) -> Dict[str, Any]:
        return {
            "id": entry_id,
            "signature": self.signature,
            "task_class": self.task_class,
            "winning_params": self.winning_params(),
            "avg_latency_ms": int(statistics.median(self.latencies)) if self.latencies else 0,
            "avg_tokens": int(statistics.median(self.tokens)) if self.tokens else 0,
            "confidence": self.confidence(),
            "sample_count": self.sample_count,
            "first_seen": self.first_seen.isoformat(),
            "last_seen": self.last_seen.isoformat(),
        }


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def normalize_tools(tools: Iterable[str]) -> List[str]:
    """Lowercase, strip version suffixes, collapse repeats."""
    seq: List[str] = []
    for t in tools or []:
        name = str(t).strip().lower().split("@")[0].split(":")[0]
        if not name:
            continue
        if seq and seq[-1] == name:
            continue
        seq.append(name)
    return seq


def schema_hash(input_schema: Any) -> str:
    blob = json.dumps(input_schema, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def make_signature(task_class: str, tools: List[str], input_schema: Any) -> str:
    payload = "|".join([task_class or "unknown", ",".join(tools), schema_hash(input_schema)])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def make_id(signature: str) -> str:
    return "kb_" + signature[:16]


def iter_traces(path: Path) -> Iterator[Dict[str, Any]]:
    if not path.exists():
        return
    if path.is_dir():
        files = sorted(path.rglob("*.json*"))
    else:
        files = [path]
    for f in files:
        try:
            with f.open("r", encoding="utf-8") as fh:
                text = fh.read().strip()
        except OSError as exc:
            print(f"[warn] unreadable trace {f}: {exc}", file=sys.stderr)
            continue
        if f.suffix == ".jsonl" or "\n" in text:
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
        else:
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, list):
                yield from (o for o in obj if isinstance(o, dict))
            elif isinstance(obj, dict):
               