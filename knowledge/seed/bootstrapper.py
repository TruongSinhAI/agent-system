```python
"""KnowledgeBootstrapper — nightly distillation of completed task traces.

For each of the 969 daily tasks the bootstrapper captures
(task_type, input_signature, tool_sequence, duration_ms, output_hash) and
emits distilled entries into ``knowledge/entries/*.json`` using the schema::

    {
      "id":               str,
      "pattern":          str,
      "task_type":        str,
      "winning_strategy": list[str],
      "avg_duration_ms":  float,
      "sample_count":     int,
      "last_confirmed":   str  # ISO-8601 date
    }

CLI:
    kb bootstrap --dry-run
    kb bootstrap --apply
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

DAILY_TASK_COUNT = 969
ENTRY_SCHEMA_FIELDS = (
    "id",
    "pattern",
    "task_type",
    "winning_strategy",
    "avg_duration_ms",
    "sample_count",
    "last_confirmed",
)


@dataclass(frozen=True)
class TraceRecord:
    """One captured observation from a completed task."""

    task_type: str
    input_signature: str
    tool_sequence: tuple[str, ...]
    duration_ms: float
    output_hash: str

    @classmethod
    def from_mapping(cls, raw: dict) -> "TraceRecord":
        return cls(
            task_type=str(raw["task_type"]),
            input_signature=str(raw["input_signature"]),
            tool_sequence=tuple(raw["tool_sequence"]),
            duration_ms=float(raw["duration_ms"]),
            output_hash=str(raw["output_hash"]),
        )


@dataclass
class KnowledgeEntry:
    id: str
    pattern: str
    task_type: str
    winning_strategy: list[str]
    avg_duration_ms: float
    sample_count: int
    last_confirmed: str

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "pattern": self.pattern,
            "task_type": self.task_type,
            "winning_strategy": self.winning_strategy,
            "avg_duration_ms": self.avg_duration_ms,
            "sample_count": self.sample_count,
            "last_confirmed": self.last_confirmed,
        }


def _median_tool_sequence(sequences: Sequence[tuple[str, ...]]) -> list[str]:
    """Element-wise median tool of the clustered sequences.

    Sequences are padded with the modal (most common) tool so that the
    element-wise median is well defined; trailing padding is stripped.
    """
    if not sequences:
        return []

    width = max(len(s) for s in sequences)
    modal = _modal_tool(sequences)
    padded = [tuple(list(s) + [modal] * (width - len(s))) for s in sequences]

    median: list[str] = []
    for i in range(width):
        column = [row[i] for row in padded]
        median.append(statistics.mode(column) if len(set(column)) == 1 else _mode(column))

    while median and median[-1] == modal:
        median.pop()
    return median


def _mode(column: Sequence[str]) -> str:
    counts: dict[str, int] = defaultdict(int)
    for tool in column:
        counts[tool] += 1
    return max(sorted(counts), key=lambda t: counts[t])


def _modal_tool(sequences: Sequence[tuple[str, ...]]) -> str:
    counts: dict[str, int] = defaultdict(int)
    for seq in sequences:
        for tool in seq:
            counts[tool] += 1
    if not counts:
        return "noop"
    return _mode(sorted(counts))


def _entry_id(task_type: str, strategy: Sequence[str], day: date) -> str:
    digest = hashlib.sha1(
        f"{task_type}|{'->'.join(strategy)}|{day.isoformat()}".encode()
    ).hexdigest()[:12]
    return f"kb-{task_type}-{digest}"


class KnowledgeBootstrapper:
    """Auto-extracts knowledge entries from completed task traces."""

    def __init__(
        self,
        entries_dir: Path = Path("knowledge/entries"),
        traces: Iterable[dict] | None = None,
        day: date | None = None,
    ) -> None:
        self.entries_dir = Path(entries_dir)
        self.traces: list[TraceRecord] = [
            TraceRecord.from_mapping(t) for t in (traces or [])
        ]
        self.day = day or datetime.now(timezone.utc).date()

    # ---------------------------------------------------------------- capture
    def capture(self, raw: dict) -> TraceRecord:
        record = TraceRecord.from_mapping(raw)
        self.traces.append(record)
        return record

    # -------------------------------------------------------------- cluster
    def cluster_by_task_type(self) -> dict[str, list[TraceRecord]]:
        clusters: dict[str, list[TraceRecord]] = defaultdict(list)
        for record in self.traces:
            clusters[record.task_type].append(record)
        return dict(clusters)

    # --------------------------------------------------------------- distill
    def distill(self) -> list[KnowledgeEntry]:
        entries: list[KnowledgeEntry] = []
        for task_type, records in sorted(self.cluster_by_task_type().items()):
            sequences = [r.tool_sequence for r in records]
            strategy = _median_tool_sequence(sequences)
            entries.append(
                KnowledgeEntry(
                    id=_entry_id(task_type, strategy, self.day),
                    pattern=f"{task_type}:{'->'.join(strategy) or 'noop'}",
                    task_type=task_type,
                    winning_strategy=strategy,
                    avg_duration_ms=round(
                        statistics.fmean(r.duration_ms for r in records), 3
                    ),
                    sample_count=len(records),
                    last_confirmed=self.day.isoformat(),
                )
            )
        return entries

    # ----------------------------------------------------------------- write
    def write(self, entries: Sequence[KnowledgeEntry]) -> list[Path]:
        self.entries_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for entry in entries:
            path = self.entries_dir / f"{entry.id}.json"
            path.write_text(
                json.dumps(entry.to_dict(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            written.append(path)
        return written

    # ------------------------------------------------------------------- run
    def bootstrap(self, apply: bool = False) -> list[KnowledgeEntry]:
        entries = self.distill()
        if apply:
            self.write(entries)
        return entries


def _load_traces(path: Path | None) -> list[dict]:
    if path is None:
        return []
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kb")
    sub = parser.add_subparsers(dest="command", required=True)

    boot = sub.add_parser("bootstrap", help="distill knowledge from today's traces")
    mode = boot.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="print entries, write nothing")
    mode.add_argument("--apply", action="store_true", help="write entries to disk")
    boot.add_argument("--traces", type=Path, default=None, help="trace JSON file")
    boot.add_argument("--entries-dir", type=Path, default=Path("knowledge/entries"))

    args = parser.parse_args(argv)

    if args.command != "bootstrap":
        return 2

    kb = KnowledgeBootstrapper(
        entries_dir=args.entries_dir, traces=_load_traces(args.traces)
    )
    entries = kb.bootstrap(apply=args.apply)

    if args.dry_run:
        for entry in entries:
            print(json.dumps(entry.to_dict(), sort_keys=True))
        print(f"# {len(entries)} entries from {len(kb.traces)} traces (dry-run)")