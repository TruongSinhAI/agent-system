```python
"""Playbook router.

Runs before task execution. Hashes the incoming task signature, looks it up in
kb/entries, and if a confirmed playbook exists, executes the recorded
tool/param sequence directly and skips planning. Every task logs
`route=playbook` or `route=planned`.

CLI:
    kb promote <signature> --from-trace <id>   hand-author a playbook for a
                                               high-volume signature that has
                                               not yet hit the 3x threshold
    kb demote <id>                             retire a playbook whose success
                                               rate drops below 95% over a
                                               rolling 50 runs
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, Iterable, List, Optional

KB_DIR = os.environ.get("KB_DIR", "kb")
ENTRIES_PATH = os.path.join(KB_DIR, "entries")
CONFIRM_THRESHOLD = 3
ROLLING_WINDOW = 50
MIN_SUCCESS_RATE = 0.95


# --------------------------------------------------------------------------
# signature
# --------------------------------------------------------------------------

def task_signature(task: Dict[str, Any]) -> str:
    """Stable hash of the task signature (goal + tool surface, no args)."""
    payload = json.dumps(
        {
            "goal": task.get("goal"),
            "tools": sorted(task.get("tools", [])),
            "constraints": task.get("constraints", {}),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# playbook records
# --------------------------------------------------------------------------

@dataclass
class Playbook:
    id: str
    signature: str
    steps: List[Dict[str, Any]]
    confirmed: bool = False
    count: int = 0
    origin: str = "auto"          # auto | promoted
    from_trace: Optional[str] = None
    runs: List[bool] = field(default_factory=list)   # rolling success flags
    retired: bool = False

    def success_rate(self) -> Optional[float]:
        window = self.runs[-ROLLING_WINDOW:]
        if not window:
            return None
        return sum(1 for r in window if r) / len(window)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Playbook":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


# --------------------------------------------------------------------------
# kb store
# --------------------------------------------------------------------------

class KB:
    def __init__(self, path: str = ENTRIES_PATH):
        self.path = path
        self.entries: Dict[str, Playbook] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        with open(self.path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                pb = Playbook.from_dict(json.loads(line))
                self.entries[pb.signature] = pb

    def _flush(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            for pb in self.entries.values():
                fh.write(json.dumps(pb.to_dict(), sort_keys=True) + "\n")
        os.replace(tmp, self.path)

    def lookup(self, signature: str) -> Optional[Playbook]:
        pb = self.entries.get(signature)
        if pb is None or pb.retired or not pb.confirmed:
            return None
        return pb

    def record(self, signature: str, success: bool) -> None:
        pb = self.entries.get(signature)
        if pb is None:
            return
        pb.runs.append(success)
        pb.count += 1
        if len(pb.runs) > ROLLING_WINDOW:
            pb.runs = pb.runs[-ROLLING_WINDOW:]
        self._flush()

    def observe(self, signature: str) -> None:
        """Count an occurrence; confirm at the 3x threshold."""
        pb = self.entries.get(signature)
        if pb is None:
            pb = Playbook(id=signature, signature=signature, steps=[])
            self.entries[signature] = pb
        pb.count += 1
        if pb.count >= CONFIRM_THRESHOLD:
            pb.confirmed = True
        self._flush()


# --------------------------------------------------------------------------
# router
# --------------------------------------------------------------------------

class Router:
    def __init__(self, kb: KB, planner: Callable[[Dict[str, Any]], List[Dict[str, Any]]],
                 executor: Callable[[Dict[str, Any], List[Dict[str, Any]]], bool],
                 log: Callable[[str], None] = print):
        self.kb = kb
        self.planner = planner
        self.executor = executor
        self.log = log

    def run(self, task: Dict[str, Any]) -> bool:
        sig = task_signature(task)
        pb = self.kb.lookup(sig)

        if pb is not None:
            self.log(f"route=playbook signature={sig} playbook={pb.id}")
            ok = self.executor(task, pb.steps)
        else:
            self.kb.observe(sig)
            self.log(f"route=planned signature={sig}")
            ok = self.executor(task, self.planner(task))

        self.kb.record(sig, ok)
        return ok


# --------------------------------------------------------------------------
# kb promote / kb demote
# --------------------------------------------------------------------------

def promote(kb: KB, signature: str, from_trace: str,
            steps: List[Dict[str, Any]]) -> Playbook:
    """Hand-author a playbook for a high-volume signature below threshold."""
    pb = kb.entries.get(signature)
    if pb is None:
        pb = Playbook(id=signature, signature=signature, steps=[])
    pb.steps = steps
    pb.confirmed = True
    pb.origin = "promoted"
    pb.from_trace = from_trace
    kb.entries[signature] = pb
    kb._flush()
    return pb


def demote(kb: KB, pb_id: str) -> bool:
    """Retire a playbook whose success rate is below 95% over 50 runs."""
    pb = kb.entries.get(pb_id)
    if pb is None:
        return False
    rate = pb.success_rate()
    if rate is not None and rate < MIN_SUCCESS_RATE:
        pb.retired = True
        kb._flush()
        return True
    return False


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def main(argv: List[str]) -> int:
    if len(argv) < 2:
        print("usage: kb promote <signature> --from-trace <id> [steps.json]")
        print("       kb demote <id>")
        return 2

    kb = KB()
    cmd = argv[1]

    if cmd == "promote":
        if len(argv) < 4 or argv[2] != "--from-trace":
            print("promote requires --from-trace <id>")
            return 2
        sig, trace = argv[1 + 1], argv[3]
        steps: List[Dict[str, Any]] = []
        if len(argv) > 4:
            with open(argv[4]) as fh:
                steps = json.load(fh)
        promote(kb, sig, trace, steps)
        print(f"promoted {sig} from-trace={trace}")
        return 0

    if cmd == "demote":
        if len(argv) < 3:
            print("demote requires <id>")
            return 2
        if demote(kb, argv[2]):
            print(f"demoted {argv[2]}")
            return 0
        print(f"not demoted: {argv[2]} missing or rate >= {MIN_SUCCESS_RATE}")
        return 1

    print(f"unknown command: {cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
```