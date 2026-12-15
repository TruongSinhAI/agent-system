"""optimizer — nightly cost/latency reduction agent.

Reads `metrics/health_history.jsonl`, clusters task records by prompt/tool signature,
selects the top 20 slowest / most expensive clusters, and emits one diff proposal per
cluster into `proposals/pending/`. Nothing is applied without human approval via the
CLI; applied deltas are logged back into the KB as `optimization` entries.

CLI:
    optimizer list
    optimizer apply <id>
    optimizer reject <id>
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

ROOT = Path(os.environ.get("AGENT_ROOT", Path(__file__).resolve().parent))
METRICS = ROOT / "metrics" / "health_history.jsonl"
PROPOSALS = ROOT / "proposals" / "pending"
APPLIED = ROOT / "proposals" / "applied"
REJECTED = ROOT / "proposals" / "rejected"
KB = ROOT / "kb" / "entries.jsonl"

TOP_N = 20
BATCH_WINDOW = 4
CACHE_TTL_S = 900
TRIM_MAX_CHARS = 400


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
@dataclass
class TaskRecord:
    cluster: str
    ts: float
    latency_ms: float
    tokens: int
    cost_usd: float
    prompt: str
    tool_calls: list[str] = field(default_factory=list)
    n: int = 1

    @classmethod
    def from_json(cls, raw: dict) -> "TaskRecord":
        return cls(
            cluster=raw.get("cluster") or raw.get("task_id", "unknown"),
            ts=float(raw.get("ts", time.time())),
            latency_ms=float(raw.get("latency_ms", 0.0)),
            tokens=int(raw.get("tokens", 0)),
            cost_usd=float(raw.get("cost_usd", 0.0)),
            prompt=raw.get("prompt", ""),
            tool_calls=list(raw.get("tool_calls", [])),
            n=int(raw.get("n", 1)),
        )


def load_records(path: Path = METRICS) -> list[TaskRecord]:
    if not path.exists():
        return []
    out: list[TaskRecord] = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(TaskRecord.from_json(json.loads(line)))
            except json.JSONDecodeError:
                continue
    return out


def cluster_records(records: Iterable[TaskRecord]) -> dict[str, list[TaskRecord]]:
    buckets: dict[str, list[TaskRecord]] = {}
    for r in records:
        buckets.setdefault(r.cluster, []).append(r)
    return buckets


def top_clusters(buckets: dict[str, list[TaskRecord]], n: int = TOP_N) -> list[tuple[str, dict]]:
    scored: list[tuple[str, dict, float]] = []
    for cluster, rows in buckets.items():
        lat = [r.latency_ms for r in rows]
        cost = sum(r.cost_usd for r in rows)
        toks = sum(r.tokens for r in rows)
        scored.append(
            (
                cluster,
                {
                    "runs": len(rows),
                    "p50_latency_ms": statistics.median(lat) if lat else 0.0,
                    "max_latency_ms": max(lat) if lat else 0.0,
                    "tokens": toks,
                    "cost_usd": round(cost, 6),
                    "sample_prompt": rows[0].prompt if rows else "",
                    "tool_calls": sorted({t for r in rows for t in r.tool_calls}),
                },
                cost * 1000 + (statistics.median(lat) if lat else 0.0),
            )
        )
    scored.sort(key=lambda t: t[2], reverse=True)
    return [(c, s) for c, s, _ in scored[:n]]


# --------------------------------------------------------------------------- #
# proposal generation
# --------------------------------------------------------------------------- #
def diff_prompt_trimming(cluster: str, stats: dict) -> tuple[str, int, float]:
    prompt = stats["sample_prompt"]
    if len(prompt) <= TRIM_MAX_CHARS:
        return "", 0, 0.0
    trimmed = prompt[:TRIM_MAX_CHARS].rstrip() + " …[trimmed]"
    saved_tokens = max(0, (len(prompt) - len(trimmed)) // 4)
    saved_ms = saved_tokens * 1.2
    diff = (
        f"--- a/prompts/{cluster}.txt\n"
        f"+++ b/prompts/{cluster}.txt\n"
        f"@@ prompt trimming @@\n-{prompt}\n+{trimmed}\n"
    )
    return diff, saved_tokens, saved_ms


def diff_tool_caching(cluster: str, stats: dict) -> tuple[str, int, float]:
    dupes = [t for t in stats["tool_calls"] if stats["runs"] > 1]
    if not dupes:
        return "", 0, 0.0
    diff = (
        f"--- a/agents/{cluster}.py\n"
        f"+++ b/agents/{cluster}.py\n"
        f"@@ cache identical tool calls (ttl={CACHE_TTL_S}s) @@\n"
        + "".join(f"+  cache.wrap({t!r}, ttl={CACHE_TTL_S})\n" for t in dupes)
    )
    saved_tokens = len(dupes) * 180
    saved_ms = len(dupes) * 240
    return diff, saved_tokens, saved_ms


def diff_batching(cluster: str, stats: dict) -> tuple[str, int, float]:
    if stats["runs"] < BATCH_WINDOW:
        return "", 0, 0.0
    diff = (
        f"--- a/agents/{cluster}.py\n"
        f"+++ b/agents/{cluster}.py\n"
        f"@@ batch up to {BATCH_WINDOW} requests per round-trip @@\n"
        f"+  batcher.submit(group_size={BATCH_WINDOW})\n"
    )
    saved_tokens = 0
    saved_ms = (stats["runs"] // BATCH_WINDOW) * stats["max_latency_ms"] * 0.6
    return diff, saved_tokens, saved_ms


def build_proposal(cluster: str, stats: dict) -> dict | None:
    parts = [
        diff_prompt_trimming(cluster, stats),
        diff_tool_caching(cluster, stats),
        diff_batching(cluster, stats),
    ]
    diffs = [p for p in parts if p[0]]
    if not diffs:
        return None
    saved_tokens = sum(p[1] for p in diffs)
    saved_ms = sum(p[2] for p in diffs)
    return {
        "id": uuid.uuid4().hex[:12],
        "cluster": cluster,
        "created": time.time(),
        "stats": stats,
        "diff": "\n".join(p[0] for p in diffs),
        "actions": [p[0].split("@@")[1].strip() for p in diffs],
        "estimated": {
            "token_saving": saved_tokens,
            "latency_saving_ms": round(saved_ms, 1),
            "cost_saving_usd": round(saved_tokens * 0.000002 + saved_ms / 1e6 * 0.0001, 6),
        },
        "status": "pending",
    }


def write_proposal(prop: dict) -> Path:
    PROPOSALS.mkdir(parents=True, exist_ok=True)
    path = PROPOSALS / f"{prop['id']}.json"
    path.write_text(json.dumps(prop, indent=2))
    return path


