```python
"""Weekly batch job: mine reusable prompt patterns from successful task records.

Groups successful task records by the signature ``(task_type, tool_sequence)``,
keeps signatures that occur 10 or more times, and for each surviving signature
emits a ``prompt_tweak`` suggestion proposing a reusable template in which the
shared tool sequence is pre-filled and the variable slots are marked ``{input}``.

Suggestions are written to ``data/suggestions/patterns.json`` and surfaced by
``cli/suggest.py --list`` (this module is importable as that entry point).
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Sequence, Tuple

RECORDS_PATH = os.environ.get("PATTERNS_RECORDS", "data/records/tasks.jsonl")
SUGGESTIONS_PATH = os.environ.get("PATTERNS_SUGGESTIONS", "data/suggestions/patterns.json")
MIN_OCCURRENCES = 10
WEEK = timedelta(days=7)

Signature = Tuple[str, Tuple[str, ...]]


# --------------------------------------------------------------------------- #
# record loading
# --------------------------------------------------------------------------- #
def load_records(path: str = RECORDS_PATH) -> List[dict]:
    if not os.path.exists(path):
        return []
    records: List[dict] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def is_successful(record: dict) -> bool:
    return bool(record.get("success")) and record.get("status") != "failed"


def signature_of(record: dict) -> Signature | None:
    task_type = record.get("task_type")
    tools = record.get("tool_sequence") or []
    if not task_type or not tools:
        return None
    return (str(task_type), tuple(str(tool) for tool in tools))


# --------------------------------------------------------------------------- #
# mining
# --------------------------------------------------------------------------- #
def group_signatures(records: Iterable[dict]) -> Counter:
    counts: Counter = Counter()
    for record in records:
        if not is_successful(record):
            continue
        sig = signature_of(record)
        if sig is not None:
            counts[sig] += 1
    return counts


def build_template(task_type: str, tool_sequence: Sequence[str]) -> str:
    chain = " -> ".join(tool_sequence)
    return (
        f"[{task_type}] run tools: {chain} | "
        f"prompt: {{input}} | slots: {{input}}"
    )


def make_suggestion(sig: Signature, occurrences: int, now: datetime) -> dict:
    task_type, tool_sequence = sig
    return {
        "id": f"prompt_tweak:{task_type}:{'-'.join(tool_sequence)}",
        "kind": "prompt_tweak",
        "task_type": task_type,
        "tool_sequence": list(tool_sequence),
        "occurrences": occurrences,
        "template": build_template(task_type, tool_sequence),
        "variable_slots": ["{input}"],
        "created_at": now.isoformat(),
        "expires_at": (now + WEEK).isoformat(),
    }


def mine_patterns(records: Iterable[dict], now: datetime | None = None) -> List[dict]:
    now = now or datetime.now(timezone.utc)
    counts = group_signatures(records)
    suggestions = [
        make_suggestion(sig, count, now)
        for sig, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if count >= MIN_OCCURRENCES
    ]
    return suggestions


# --------------------------------------------------------------------------- #
# persistence
# --------------------------------------------------------------------------- #
def write_suggestions(suggestions: Sequence[dict], path: str = SUGGESTIONS_PATH) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "min_occurrences": MIN_OCCURRENCES,
        "count": len(suggestions),
        "suggestions": list(suggestions),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def read_suggestions(path: str = SUGGESTIONS_PATH) -> List[dict]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    return payload.get("suggestions", [])


# --------------------------------------------------------------------------- #
# weekly batch job
# --------------------------------------------------------------------------- #
def run_weekly_batch(records_path: str = RECORDS_PATH, out_path: str = SUGGESTIONS_PATH) -> int:
    suggestions = mine_patterns(load_records(records_path))
    write_suggestions(suggestions, out_path)
    return len(suggestions)


# --------------------------------------------------------------------------- #
# cli/suggest.py --list
# --------------------------------------------------------------------------- #
def list_suggestions(path: str = SUGGESTIONS_PATH) -> None:
    suggestions = read_suggestions(path)
    if not suggestions:
        print("no prompt_tweak suggestions (run the weekly batch job)")
        return
    for item in suggestions:
        print(
            f"{item['id']}\t{item['kind']}\t"
            f"n={item['occurrences']}\t{item['template']}"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="suggest.py")
    parser.add_argument("--list", action="store_true", help="list stored prompt_tweak suggestions")
    parser.add_argument("--run-weekly", action="store_true", help="run the weekly batch job now")
    parser.add_argument("--records", default=RECORDS_PATH)
    parser.add_argument("--out", default=SUGGESTIONS_PATH)
    args = parser.parse_args(argv)

    if args.run_weekly:
        print(f"wrote {run_weekly_batch(args.records, args.out)} suggestions to {args.out}")
    if args.list or not (args.run_weekly):
        list_suggestions(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```