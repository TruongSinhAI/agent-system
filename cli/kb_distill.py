```python
"""cli/__main__.py — kb CLI: harvest, distill, stats, prune.

Usage:
    kb harvest --since 7d
    kb distill
    kb stats
    kb prune --older 90d --unused 0
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("KB_ROOT", Path.cwd()))
TASK_LOG_DIR = ROOT / "logs" / "tasks"
KNOWLEDGE_DIR = ROOT / "knowledge"
DISTILLED_DIR = KNOWLEDGE_DIR / "entries" / "distilled"
RAW_DIR = KNOWLEDGE_DIR / "entries" / "raw"
INDEX_PATH = KNOWLEDGE_DIR / "index.json"
HARVEST_PATH = KNOWLEDGE_DIR / "harvest.json"

MIN_CLUSTER_SIZE = 3
DEFAULT_SINCE = "7d"
DEFAULT_OLDER = "90d"
DEFAULT_UNUSED = 0

DURATION_RE = re.compile(r"^\d+(?:\.\d+)?(?:ms|s|m|h|d)$")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def parse_duration(value: str) -> timedelta:
    """Parse '7d', '36h', '500ms', '12m', '3s' into a timedelta."""
    if not DURATION_RE.match(value):
        raise argparse.ArgumentTypeError(
            f"invalid duration {value!r}; expected e.g. 7d, 36h, 500ms, 12m, 3s"
        )
    num, unit = value[:-2], value[-2:]
    amount = float(num)
    return {
        "ms": timedelta(milliseconds=amount),
        "s": timedelta(seconds=amount),
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
    }[unit]


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def prompt_hash(prompt: str) -> str:
    return hashlib.sha1(" ".join(prompt.lower().split()).encode()).hexdigest()[:12]


def read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return default


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


# --------------------------------------------------------------------------- #
# harvest
# --------------------------------------------------------------------------- #
@dataclass
class TaskRecord:
    task_type: str
    prompt: str
    tools: List[str]
    duration_ms: int
    success: bool
    ts: datetime
    phash: str = field(init=False)

    def __post_init__(self) -> None:
        self.phash = prompt_hash(self.prompt)


def iter_task_logs(since: datetime) -> Iterable[TaskRecord]:
    if not TASK_LOG_DIR.exists():
        return
    for path in sorted(TASK_LOG_DIR.glob("*.json")):
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        if mtime < since:
            continue
        for line in read_json(path, []):
            try:
                ts = datetime.fromisoformat(line["ts"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if ts < since:
                continue
            yield TaskRecord(
                task_type=line.get("task_type", "unknown"),
                prompt=line.get("prompt", ""),
                tools=list(line.get("tools", [])),
                duration_ms=int(line.get("duration_ms", 0)),
                success=bool(line.get("success", False)),
                ts=ts,
            )


def cmd_harvest(args) -> int:
    since = now() - args.since
    clusters: Dict[Tuple[str, str], List[TaskRecord]] = defaultdict(list)
    total = 0
    for rec in iter_task_logs(since):
        total += 1
        if rec.success:
            clusters[(rec.task_type, rec.phash)].append(rec)

    payload = {
        "harvested_at": iso(now()),
        "since": iso(since),
        "records": total,
        "clusters": [
            {
                "task_type": tt,
                "prompt_hash": ph,
                "count": len(rs),
                "template_prompt": rs[0].prompt,
                "tools": Counter(t for r in rs for t in r.tools).most_common(8),
            }
            for (tt, ph), rs in sorted(clusters.items(), key=lambda kv: -len(kv[1]))
        ],
    }
    write_json(HARVEST_PATH, payload)
    print(f"harvested {total} records since {iso(since)} -> {len(payload['clusters'])} clusters")
    return 0


# --------------------------------------------------------------------------- #
# distill
# --------------------------------------------------------------------------- #
def llm_summarize(template_prompt: str, tools: Sequence[str]) -> str:
    """LLM summarization pass; falls back to a heuristic template."""
    try:
        out = subprocess.run(
            ["llm", "summarize", "--max-tokens", "200"],
            input=template_prompt,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return out.stdout.strip()
    except (FileNotFoundError, subprocess.SubprocessError):
        steps = " -> ".join(tools) or "(no tools)"
        return f"Generalized procedure for this task class. Canonical tool sequence: {steps}."


def slugify(text: str, limit: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit] or "entry"


def cmd_distill(args) -> int:
    harvest = read_json(HARVEST_PATH, None)
    if not harvest:
        print("no harvest data; run `kb harvest` first", file=sys.stderr)
        return 1

    DISTILLED_DIR.mkdir(parents=True, exist_ok=True)
    written = 0
    for cluster in harvest["clusters"]:
        if cluster["count"] < MIN_CLUSTER_SIZE:
            continue
        tt = cluster["task_type"]
        ph = cluster["prompt_hash"]
        durations = [c["duration_ms"] for c in cluster.get("samples", [])] or [0]
        p50 = int(statistics.median(durations))
        p95 = int(sorted(durations)[max(0, int(len(durations) * 0.95) - 1)])
        body = llm_summarize(cluster["template_prompt"], [t for t, _ in cluster["tools"]])
        confidence = min(0.99, round(cluster["count"] / (cluster["count"] + 5), 2))
        path = DISTILLED_DIR / f"{slugify(tt)}-{ph}.md"
        path.write_text(
            "\n".join(
                [
                    "---",
                    f"task_type: {tt}",
                    f"frequency: {cluster['count']}",
                    f"avg_duration_ms: {p50}",
                    f"last_seen: {iso(now())}",
                    f"confidence: {confidence}",
                    "---",
                    "",
                    f"## {tt}",
                    "",
                    body,
                    "",
                    f"- p50 duration: {p50}ms",
                    f"- p95 duration: {p95}ms",
                    f"- canonical tools: {', '.join(t for t, _ in cluster['tools']) or 'none'}",
                    "",
                ]
            )
        )
        written += 1
    print(f"distilled {written} entries into {DISTILLED_DIR}")
    return 0


# --------------------------------------------------------------------------- #
# stats
# --------------------------------------------------------------------------- #
def frontmatter(path: Path) -> Dict[str, str