"""Weekly self-review agent.

Invoked by cron::

    0 6 * * 1 python -m src.agents.self_review

Reads the last 7 days of traces and metrics, groups them by ``task_type``,
and for the 3 highest-volume task types produces:

  (a) 2-3 concrete prompt or rule diffs,
  (b) an estimated token / latency saving for each diff,
  (c) a knowledge entry summarising the finding.

The report is written to ``reports/weekly_review_<date>.md``.  Every proposed
diff is also appended to ``proposals/pending/`` as a patch file that requires a
human merge.  Proposal acceptance rate is recorded as a meta-metric in
``metrics/meta.json`` and emitted with the weekly run.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import unified_diff
from pathlib import Path
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
TRACES_DIR = REPO_ROOT / "traces"
METRICS_DIR = REPO_ROOT / "metrics"
REPORTS_DIR = REPO_ROOT / "reports"
PROPOSALS_PENDING = REPO_ROOT / "proposals" / "pending"
PROPOSALS_MERGED = REPO_ROOT / "proposals" / "merged"
KNOWLEDGE_FILE = REPO_ROOT / "knowledge" / "entries.jsonl"
META_METRICS_FILE = METRICS_DIR / "meta.json"

WINDOW_DAYS = 7
TOP_N_TASK_TYPES = 3
MAX_DIFFS_PER_TASK_TYPE = 3

CRON_SCHEDULE = "0 6 * * 1"
CRON_COMMAND = "python -m src.agents.self_review"


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class TraceRecord:
    ts: datetime
    task_type: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float
    prompt_id: str
    rule_ids: Sequence[str] = ()
    ok: bool = True


@dataclass
class TaskTypeBucket:
    task_type: str
    traces: list[TraceRecord] = field(default_factory=list)

    @property
    def volume(self) -> int:
        return len(self.traces)

    @property
    def total_tokens(self) -> int:
        return sum(t.prompt_tokens + t.completion_tokens for t in self.traces)

    @property
    def mean_latency_ms(self) -> float:
        if not self.traces:
            return 0.0
        return sum(t.latency_ms for t in self.traces) / len(self.traces)

    @property
    def failure_rate(self) -> float:
        if not self.traces:
            return 0.0
        return sum(1 for t in self.traces if not t.ok) / len(self.traces)


@dataclass
class ProposedDiff:
    task_type: str
    title: str
    target_path: str
    before: str
    after: str
    est_token_saving_pct: float
    est_latency_saving_ms: float
    rationale: str

    def patch_text(self, proposal_id: str, created: datetime) -> str:
        diff = "".join(
            unified_diff(
                self.before.splitlines(keepends=True),
                self.after.splitlines(keepends=True),
                fromfile=f"a/{self.target_path}",
                tofile=f"b/{self.target_path}",
            )
        )
        header = (
            f"# proposal: {proposal_id}\n"
            f"# task_type: {self.task_type}\n"
            f"# title: {self.title}\n"
            f"# created: {created.isoformat()}\n"
            f"# est_token_saving_pct: {self.est_token_saving_pct:.1f}\n"
            f"# est_latency_saving_ms: {self.est_latency_saving_ms:.0f}\n"
            f"# status: pending_human_merge\n"
            f"# merge: git apply proposals/pending/{proposal_id}.patch\n"
        )
        return header + diff

    def summary_line(self) -> str:
        return (
            f"- **{self.title}** ({self.target_path}) — "
            f"~{self.est_token_saving_pct:.0f}% tokens, "
            f"~{self.est_latency_saving_ms:.0f} ms/call"
        )


# --------------------------------------------------------------------------
# Input loading
# --------------------------------------------------------------------------
def _window_start(now: datetime) -> datetime:
    return now - timedelta(days=WINDOW_DAYS)


def load_traces(now: datetime) -> list[TraceRecord]:
    start = _window_start(now)
    records: list[TraceRecord] = []
    if not TRACES_DIR.exists():
        return records
    for path in sorted(TRACES_DIR.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = datetime.fromtimestamp(obj["ts"], tz=timezone.utc)
            if ts < start or ts > now:
                continue
            records.append(
                TraceRecord(
                    ts=ts,
                    task_type=obj.get("task_type", "unknown"),
                    prompt_tokens=int(obj.get("prompt_tokens", 0)),
                    completion_tokens=int(obj.get("completion_tokens", 0)),
                    latency_ms=float(obj.get("latency_ms", 0.0)),
                    prompt_id=obj.get("prompt_id", "default"),
                    rule_ids=tuple(obj.get("rule_ids", ())),
                    ok=bool(obj.get("ok", True)),
                )
            )
    return records


def load_metrics(now: datetime) -> dict:
    start = _window_start(now)
    out: dict = {}
    if not METRICS_DIR.exists():
        return out
    for path in sorted(METRICS_DIR.glob("*.json")):
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        ts = obj.get("ts")
        if not ts:
            continue
        when = datetime.fromtimestamp(ts, tz=timezone.utc)
        if start <= when <= now:
            out[path.stem] = obj
    return out


def group_by_task_type(traces: Iterable[TraceRecord]) -> list[TaskTypeBucket]:
    buckets: dict[str, TaskTypeBucket] = {}
    for t in traces:
        buckets.setdefault(t.task_type, TaskTypeBucket(task_type=t.task_type)).traces.append(t)
    return sorted(buckets.values(), key=lambda b: b.volume, reverse=True)


# --------------------------------------------------------------------------
# Diff generation
# --------------------------------------------------------------------------
def _est_savings(bucket: TaskTypeBucket, trimmed_tokens: int, trimmed_ms: float) -> tuple[float, float]:
    total = bucket.total_tokens or 1
    calls = bucket.volume or 1
    return (
        100.0 * trimmed_tokens / total,
        trimmed_ms,
    )


def generate_diffs(bucket: TaskTypeBucket) -> list[ProposedDiff]:
    """Produce up to MAX_DIFFS_PER_TASK_TYPE concrete prompt/rule diffs."""
    diffs: list[ProposedDiff] = []
    mean_prompt_tokens = bucket.total_tokens / max(bucket.volume, 1)
    mean_latency = bucket.mean_latency_ms

    # (a) Trim verbose system preamble on the highest-volume task type.
    if mean_prompt_tokens > 1200:
        trimmed = int(mean_prompt_tokens * 0.18)
        pct, ms = _est_savings(bucket, trimmed * bucket.volume, mean_latency * 0.09)
        diffs.append(
            ProposedDiff(
                task_type=bucket.task_type,
                title="Collapse duplicated system preamble",
                target_path=f"prompts/{bucket.task_type}/system.md",
                before=(
                    "You are a careful assistant.\n"
                    "Follow the output contract exactly.\