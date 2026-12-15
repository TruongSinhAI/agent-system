```python
"""Knowledge distillation for successful task traces.

Runs at the end of each day: the top-N highest-value successful task traces are
converted into reusable knowledge entries and appended to
``knowledge/entries.jsonl``.

An entry is only promoted once the same task signature has been solved at least
``min_count`` times (default 3), so only repeatedly-solved tasks become entries.
"""

import hashlib
import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

KNOWLEDGE_DIR = "knowledge"
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.jsonl")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_args(arguments: Any) -> str:
    try:
        blob = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        blob = repr(arguments)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _signature(task: Dict[str, Any]) -> str:
    name = task.get("name") or task.get("task_signature") or "unknown"
    return str(name)


def _steps(trace: Dict[str, Any]) -> List[str]:
    return [str(s) for s in trace.get("tool_sequence", [])]


class KnowledgeCollector:
    """Collects task traces and distils them into knowledge entries."""

    def __init__(self, path: str = ENTRIES_PATH):
        self.path = path
        self.entries: Dict[str, Dict[str, Any]] = {}
        self._load()

    # ------------------------------------------------------------------ io

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("id"):
                    self.entries[entry["id"]] = entry

    def _append(self, entry: Dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    # ---------------------------------------------------------- distillation

    def distill(
        self,
        traces: Sequence[Dict[str, Any]],
        min_count: int = 3,
        top_n: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Convert successful traces into knowledge entries.

        Args:
            traces: task trace records from the day's run.
            min_count: promotion gate; a signature must have been solved at
                least this many times to become an entry.
            top_n: keep only the N highest-value signatures (value =
                token_cost saved per success); ``None`` keeps all that pass.

        Returns:
            The entries written (new or updated) by this pass.
        """
        groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for trace in traces or []:
            if not trace.get("success"):
                continue
            groups[_signature(trace)].append(trace)

        candidates = []
        for signature, runs in groups.items():
            if len(runs) < min_count:
                continue
            latencies = [int(r.get("latency_ms", 0) or 0) for r in runs]
            tokens = [int(r.get("token_cost", 0) or 0) for r in runs]
            retries = [int(r.get("retry_count", 0) or 0) for r in runs]
            avg_latency = sum(latencies) // len(runs)
            avg_tokens = sum(tokens) // len(runs)
            value = avg_tokens * len(runs)
            candidates.append(
                {
                    "signature": signature,
                    "runs": runs,
                    "avg_latency_ms": avg_latency,
                    "avg_tokens": avg_tokens,
                    "avg_retries": sum(retries) // len(runs),
                    "value": value,
                }
            )

        candidates.sort(key=lambda c: c["value"], reverse=True)
        if top_n is not None:
            candidates = candidates[:top_n]

        written: List[Dict[str, Any]] = []
        for cand in candidates:
            entry = self._upsert(cand)
            self._append(entry)
            written.append(entry)
        return written

    def _upsert(self, cand: Dict[str, Any]) -> Dict[str, Any]:
        signature = cand["signature"]
        existing = self.entries.get(signature)
        if existing:
            count = existing["success_count"] + len(cand["runs"])
            avg_latency = (
                existing["avg_latency_ms"] * existing["success_count"]
                + cand["avg_latency_ms"] * len(cand["runs"])
            ) // count
            avg_tokens = (
                existing["avg_tokens"] * existing["success_count"]
                + cand["avg_tokens"] * len(cand["runs"])
            ) // count
            steps = existing["steps"]
        else:
            count = len(cand["runs"])
            avg_latency = cand["avg_latency_ms"]
            avg_tokens = cand["avg_tokens"]
            steps = cand["runs"][0].get("tool_sequence", [])

        entry = {
            "id": signature,
            "kind": "pattern",
            "signature": signature,
            "steps": _steps({"tool_sequence": steps}),
            "avg_latency_ms": avg_latency,
            "avg_tokens": avg_tokens,
            "success_count": count,
            "last_seen": _now(),
            "confidence": min(1.0, round(count / 10.0, 2)),
        }
        self.entries[signature] = entry
        return entry
```