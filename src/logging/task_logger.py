"""Backfill migration: enrich task log records in logs/tasks.jsonl.

Adds the fields required by the seed and extractor pipelines:

    task_signature  sha1 of the normalized tool_sequence
    planner_mode    'template' | 'full'
    kb_hits         list of retrieved knowledge IDs
    retry_count     int
    output_bytes    int

Records that already carry a task_signature are left untouched, so the
migration is safe to re-run.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from typing import Any, Dict, Iterable, List, Sequence

TASKS_PATH = os.path.join("logs", "tasks.jsonl")
PLANNER_MODES = ("template", "full")


def normalize_tool_sequence(tool_sequence: Any) -> str:
    """Return a canonical, stable representation of a tool sequence.

    Tolerates None, a bare string, or a list of strings / mappings. Mappings
    are reduced to their sorted key/value pairs so that key ordering in the
    source log never changes the resulting signature.
    """
    if tool_sequence is None:
        items: List[Any] = []
    elif isinstance(tool_sequence, str):
        items = [tool_sequence]
    elif isinstance(tool_sequence, (list, tuple)):
        items = list(tool_sequence)
    else:
        items = [tool_sequence]

    normalized: List[Any] = []
    for item in items:
        if isinstance(item, dict):
            normalized.append(
                {k: item[k] for k in sorted(item.keys(), key=str)}
            )
        else:
            normalized.append(item)

    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_task_signature(tool_sequence: Any) -> str:
    """sha1 hex digest of the normalized tool sequence."""
    return hashlib.sha1(normalize_tool_sequence(tool_sequence).encode("utf-8")).hexdigest()


def _as_kb_hits(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        return [value.decode("utf-8") if isinstance(value, bytes) else value]
    if isinstance(value, Iterable):
        return [str(v) for v in value]
    return [str(value)]


def enrich_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of *record* with the enrichment fields populated."""
    out = dict(record)

    if not out.get("task_signature"):
        out["task_signature"] = compute_task_signature(out.get("tool_sequence"))

    mode = out.get("planner_mode")
    if mode not in PLANNER_MODES:
        out["planner_mode"] = "template"

    out["kb_hits"] = _as_kb_hits(out.get("kb_hits"))

    retry = out.get("retry_count")
    out["retry_count"] = retry if isinstance(retry, int) and not isinstance(retry, bool) else 0

    size = out.get("output_bytes")
    out["output_bytes"] = size if isinstance(size, int) and not isinstance(size, bool) else 0

    return out


def backfill(path: str = TASKS_PATH) -> Dict[str, int]:
    """Rewrite *path* in place with enriched records. Returns counters."""
    if not os.path.exists(path):
        return {"total": 0, "updated": 0, "skipped": 0, "malformed": 0}

    with open(path, "r", encoding="utf-8") as fh:
        lines = fh.readlines()

    updated = 0
    skipped = 0
    malformed = 0
    out_lines: List[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            malformed += 1
            out_lines.append(stripped + "\n")
            continue

        if not isinstance(record, dict):
            malformed += 1
            out_lines.append(stripped + "\n")
            continue

        if record.get("task_signature") and all(
            k in record for k in ("planner_mode", "kb_hits", "retry_count", "output_bytes")
        ):
            skipped += 1
            out_lines.append(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            continue

        out_lines.append(json.dumps(enrich_record(record), ensure_ascii=False, sort_keys=True) + "\n")
        updated += 1

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("".join(out_lines))
    os.replace(tmp, path)

    return {
        "total": updated + skipped + malformed,
        "updated": updated,
        "skipped": skipped,
        "malformed": malformed,
    }


def main(argv: Sequence[str]) -> int:
    path = argv[1] if len(argv) > 1 else TASKS_PATH
    stats = backfill(path)
    print(
        "task-log backfill: total={total} updated={updated} "
        "skipped={skipped} malformed={malformed}".format(**stats)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))