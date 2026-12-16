```python
"""
knowledge/bootstrap_auto_generated.py

Bootstrap pass over the last 7 days of successful task traces.

For every distinct task signature (tool sequence + input schema hash) we emit
one knowledge base entry:

    {
        "signature":        <str>,   # sha1(tool_sequence + input_schema_hash)
        "winning_sequence": [<tool_name>, ...],
        "avg_latency":      <float>, # seconds, mean over the window
        "avg_tokens":       <float>, # mean tokens consumed
        "params_used":      {param_name: <observed value or distribution>},
        "last_verified":    <iso8601 timestamp of newest contributing trace>
    }

Entries are written to knowledge/auto_generated/*.json (sharded by signature
prefix) and indexed into the existing KB store.  Only the 200 highest-frequency
signatures are kept; every generated entry is stamped confidence=0.6 and
provenance="auto".  Expected effect on the store: 0 entries -> usable baseline.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

WINDOW_DAYS = 7
MAX_SIGNATURES = 200
CONFIDENCE = 0.6
PROVENANCE = "auto"
OUT_DIR = Path("knowledge/auto_generated")
KB_STORE_PATH = Path("knowledge/kb_store.json")
TRACE_SOURCE = Path("traces")
SHARD_SIZE = 50  # entries per auto_generated/*.json shard


# --------------------------------------------------------------------------
# Trace record shape
# --------------------------------------------------------------------------

@dataclass
class Trace:
    trace_id: str
    ts: datetime
    ok: bool
    tools: Sequence[str]
    input_schema: Dict[str, Any]
    latency: float
    tokens: int
    params: Dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Signature derivation
# --------------------------------------------------------------------------

def input_schema_hash(schema: Dict[str, Any]) -> str:
    """Stable hash of the input schema (keys + types, order-insensitive)."""
    normalised = json.dumps(
        {k: type(v).__name__ for k, v in sorted(schema.items())},
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha1(normalised).hexdigest()[:12]


def make_signature(tools: Sequence[str], schema: Dict[str, Any]) -> str:
    payload = "|".join(tools) + "#" + input_schema_hash(schema)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# Trace walking
# --------------------------------------------------------------------------

def iter_recent_traces(now: Optional[datetime] = None) -> Iterator[Trace]:
    """Yield successful traces from the last WINDOW_DAYS days."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=WINDOW_DAYS)

    if not TRACE_SOURCE.exists():
        return

    for path in sorted(TRACE_SOURCE.rglob("*.json")):
        try:
            with path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue

        records = raw if isinstance(raw, list) else [raw]
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if not rec.get("ok", False):
                continue  # successful traces only
            try:
                ts = datetime.fromisoformat(str(rec["ts"])).astimezone(timezone.utc)
            except (KeyError, ValueError):
                continue
            if ts < cutoff or ts > now:
                continue
            tools = rec.get("tools") or []
            if not tools:
                continue
            yield Trace(
                trace_id=str(rec.get("trace_id", path.stem)),
                ts=ts,
                ok=True,
                tools=[str(t) for t in tools],
                input_schema=rec.get("input_schema") or {},
                latency=float(rec.get("latency", 0.0)),
                tokens=int(rec.get("tokens", 0)),
                params=rec.get("params") or {},
            )


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------

@dataclass
class Bucket:
    count: int = 0
    tools: Sequence[str] = ()
    latency_sum: float = 0.0
    token_sum: int = 0
    params: Dict[str, List[Any]] = field(default_factory=lambda: defaultdict(list))
    last_ts: Optional[datetime] = None


def aggregate(traces: Iterable[Trace]) -> Dict[str, Bucket]:
    buckets: Dict[str, Bucket] = {}
    for tr in traces:
        sig = make_signature(tr.tools, tr.input_schema)
        b = buckets.get(sig)
        if b is None:
            b = buckets[sig]
            b.tools = tuple(tr.tools)
        b.count += 1
        b.latency_sum += tr.latency
        b.token_sum += tr.tokens
        for k, v in tr.params.items():
            b.params[k].append(v)
        if b.last_ts is None or tr.ts > b.last_ts:
            b.last_ts = tr.ts
    return buckets


# --------------------------------------------------------------------------
# Entry construction
# --------------------------------------------------------------------------

def summarise_param(values: List[Any]) -> Any:
    if not values:
        return None
    uniq = sorted({json.dumps(v, sort_keys=True, default=str) for v in values})
    if len(uniq) == 1:
        return json.loads(uniq[0])
    return {"observed": len(values), "distinct": len(uniq), "top": uniq[:5]}


def build_entry(sig: str, b: Bucket) -> Dict[str, Any]:
    return {
        "signature": sig,
        "winning_sequence": list(b.tools),
        "avg_latency": round(b.latency_sum / b.count, 4) if b.count else 0.0,
        "avg_tokens": round(b.token_sum / b.count, 2) if b.count else 0.0,
        "params_used": {k: summarise_param(v) for k, v in sorted(b.params.items())},
        "last_verified": (b.last_ts or datetime.now(timezone.utc)).isoformat(),
        "frequency": b.count,
        "confidence": CONFIDENCE,
        "provenance": PROVENANCE,
    }


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def shard_name(sig: str, index: int) -> str:
    return f"{sig[:2]}_{index:04d}.json"


def write_entries(entries: List[Dict[str, Any]]) -> List[Path]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []
    for i in range(0, len(entries), SHARD_SIZE):
        chunk = entries[i : i + SHARD_SIZE]
        path = OUT_DIR / shard_name(chunk[0]["signature"], i // SHARD_SIZE)
        tmp = path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(chunk, fh, indent=2, sort_keys=True, default=str)
        os.replace(tmp, path)
        written.append(path)
    return written


def index_into_kb(entries: List[Dict[str, Any]]) -> int:
    """Merge generated entries into the existing KB store; returns new total."""
    KB_STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    store: Dict[str, Any] = {"entries": {}}
    if KB_STORE_PATH.exists():
        try:
            with KB_STORE_PATH.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict) and isinstance(loaded.get("entries"), dict):
                store = loaded
        except (OSError, json.JSONDecodeError):
            pass

    before = len(store["entries"])
    for e in entries:
        store["entries"][e["signature"]] = e
    store["updated_at"] = datetime.now(timezone.utc).iso