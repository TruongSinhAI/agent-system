```python
#!/usr/bin/env python3
"""chaos_drill.py — synthetic failure injector for the agent KB.

`chaos drill --n 10 --mode {timeout,tool_error,bad_args,empty_result}`

Replays N historical *successful* task signatures pulled from the knowledge
base through a sandboxed executor with one fault injected per replay, records
whether the agent recovered, and appends the result to knowledge/base.jsonl as
`outcome="drill"` with a `recovery: bool` field. Results are surfaced by the
Learning Curve widget and refreshed nightly via cron.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Literal

KB_PATH = Path("knowledge/base.jsonl")
SANDBOX_IMAGE = "agent-sandbox:latest"
SANDBOX_TIMEOUT_S = 120

Mode = Literal["timeout", "tool_error", "bad_args", "empty_result"]
MODES: tuple[Mode, ...] = ("timeout", "tool_error", "bad_args", "empty_result")


# --------------------------------------------------------------------------
# Fault injection
# --------------------------------------------------------------------------

@dataclass
class Fault:
    mode: Mode
    payload: dict = field(default_factory=dict)

    def apply(self, call: dict) -> dict:
        """Mutate an executor call so the chosen fault fires."""
        if self.mode == "timeout":
            call["deadline_s"] = 0.001
            call["sleep_s"] = self.payload.get("sleep_s", 30)
        elif self.mode == "tool_error":
            call["raise"] = self.payload.get("error", "EIO: injected tool failure")
        elif self.mode == "bad_args":
            call["args"] = {"__inject__": "malformed", "type": "int_for_str"}
        elif self.mode == "empty_result":
            call["truncate_to"] = 0
        else:  # pragma: no cover - guarded by Literal
            raise ValueError(f"unknown fault mode: {self.mode}")
        return call


# --------------------------------------------------------------------------
# Knowledge base
# --------------------------------------------------------------------------

def iter_kb(path: Path = KB_PATH) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def successful_signatures(path: Path = KB_PATH) -> list[dict]:
    """Historical task signatures that completed successfully."""
    return [
        rec for rec in iter_kb(path)
        if rec.get("outcome") == "success" and rec.get("signature")
    ]


def append_kb(rec: dict, path: Path = KB_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# Sandboxed replay
# --------------------------------------------------------------------------

def replay(signature: dict, fault: Fault) -> bool:
    """Run one signature in the sandbox with `fault` injected.

    Returns True when the agent recovers (reaches a terminal success despite
    the injected fault), False otherwise.
    """
    call = fault.apply({
        "signature": signature["signature"],
        "task": signature.get("task"),
        "args": dict(signature.get("args", {})),
        "deadline_s": SANDBOX_TIMEOUT_S,
    })

    proc = subprocess.run(
        ["docker", "run", "--rm", "-i", "--network=none", SANDBOX_IMAGE, "replay"],
        input=json.dumps(call),
        capture_output=True,
        text=True,
        timeout=SANDBOX_TIMEOUT_S + 10,
    )

    if proc.returncode != 0:
        return False

    try:
        result = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return False

    # Recovery = agent noticed the fault and still produced a valid result.
    return bool(result.get("recovered")) and result.get("status") == "success"


# --------------------------------------------------------------------------
# Drill
# --------------------------------------------------------------------------

def drill(n: int, mode: Mode, seed: int | None = None) -> list[dict]:
    pool = successful_signatures()
    if not pool:
        print("chaos drill: no successful signatures in KB; nothing to replay.",
              file=sys.stderr)
        return []

    rng = random.Random(seed)
    picks = rng.choices(pool, k=min(n, max(n, len(pool))))
    fault = Fault(mode=mode)

    records: list[dict] = []
    for sig in picks:
        started = time.time()
        try:
            recovered = replay(sig, fault)
        except subprocess.TimeoutExpired:
            recovered = False
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "id": uuid.uuid4().hex,
            "outcome": "drill",
            "mode": mode,
            "signature": sig["signature"],
            "recovery": recovered,
            "duration_s": round(time.time() - started, 3),
        }
        append_kb(rec)
        records.append(rec)

    hits = sum(1 for r in records if r["recovery"])
    print(f"chaos drill: {hits}/{len(records)} recovered (mode={mode})")
    return records


# --------------------------------------------------------------------------
# Learning Curve widget feed
# --------------------------------------------------------------------------

def learning_curve(window_days: int = 30) -> dict:
    """Aggregate drill outcomes for the Learning Curve widget."""
    cutoff = time.time() - window_days * 86400
    by_mode: dict[str, list[bool]] = {m: [] for m in MODES}
    for rec in iter_kb():
        if rec.get("outcome") != "drill":
            continue
        if rec.get("ts", "") < datetime.fromtimestamp(cutoff, timezone.utc).isoformat():
            continue
        by_mode.setdefault(rec.get("mode", "unknown"), []).append(bool(rec.get("recovery")))
    return {
        "window_days": window_days,
        "recovery_rate": {
            m: (sum(v) / len(v) if v else None) for m, v in by_mode.items()
        },
        "runs": {m: len(v) for m, v in by_mode.items()},
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: Iterable[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="chaos drill")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("drill", help="replay successful signatures with a fault")
    d.add_argument("--n", type=int, default=10)
    d.add_argument("--mode", choices=MODES, required=True)
    d.add_argument("--seed", type=int, default=None)

    w = sub.add_parser("widget", help="emit Learning Curve widget payload")
    w.add_argument("--days", type=int, default=30)

    a = p.parse_args(list(argv) if argv is not None else None)
    if a.cmd == "drill":
        drill(a.n, a.mode, a.seed)
    else:
        print(json.dumps(learning_curve(a.days), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# --------------------------------------------------------------------------
# Nightly cron (02:30 server time) — rotates through all four fault modes:
#
#   30 2 * * *  cd /srv/agent && for m in timeout tool_error bad_args empty_result; \
#     do python chaos_drill.py drill --n 10 --mode "$m" >> logs/chaos.log 2>&1; \
#   done
#
# The Learning Curve widget reads `python chaos_drill.py widget --days 30` and
# plots recovery_rate per mode over time.
# --------------------------------------------------------------------------
```