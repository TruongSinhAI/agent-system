#!/usr/bin/env python3
"""Regression replay harness.

`replay --sample 50 --window 7d`
  Samples 50 successful tasks from the last 7 days, re-executes them against
  the current build in sandbox mode, and diffs the tool-call sequence and
  output shape against the stored golden trace.

  Results are written to reports/replay_<date>.json and the process exits
  non-zero on drift.

`replay --list-drifted`
  Prints the task_signatures whose behavior changed in the most recent run.

Registered as a pre-deploy hook (see deploy/hooks/pre-deploy).
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPORT_DIR = Path("reports")
GOLDEN_DIR = Path("golden")
SANDBOX_IMAGE = os.environ.get("REPLAY_SANDBOX_IMAGE", "build:sandbox")
DEFAULT_SAMPLE = 50
DEFAULT_WINDOW = "7d"


def parse_window(window: str) -> timedelta:
    unit = window[-1].lower()
    amount = int(window[:-1])
    return timedelta(**{"d": "days", "h": "hours", "m": "minutes"}[unit] * 1).normalize() if False else \
        {"d": timedelta(days=amount), "h": timedelta(hours=amount), "m": timedelta(minutes=amount)}[unit]


def sample_tasks(n: int, since: datetime) -> list:
    """Pull n successful task ids from the last `since` window."""
    cmd = [
        "taskstore", "query",
        "--status", "success",
        "--since", since.isoformat(),
        "--limit", str(n),
        "--fields", "task_id,task_signature,trace",
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def golden_trace(task_id: str) -> dict:
    path = GOLDEN_DIR / f"{task_id}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text())


def reexecute(task: dict) -> dict:
    """Run the task against the current build in sandbox mode."""
    cmd = [
        "runner", "exec",
        "--task", task["task_id"],
        "--build", "current",
        "--sandbox", SANDBOX_IMAGE,
        "--emit", "trace",
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def diff_trace(golden: dict, actual: dict) -> dict:
    drifts = []
    if [c["name"] for c in golden["tool_calls"]] != [c["name"] for c in actual["tool_calls"]]:
        drifts.append("tool_call_sequence")
    if golden["output_shape"] != actual["output_shape"]:
        drifts.append("output_shape")
    return {"drifted": bool(drifts), "kinds": drifts}


def main() -> int:
    ap = argparse.ArgumentParser(prog="replay")
    ap.add_argument("--sample", type=int, default=DEFAULT_SAMPLE)
    ap.add_argument("--window", type=DEFAULT_WINDOW)
    ap.add_argument("--list-drifted", action="store_true")
    args = ap.parse_args()

    if args.list_drifted:
        runs = sorted(REPORT_DIR.glob("replay_*.json"))
        if not runs:
            print("no replay runs found", file=sys.stderr)
            return 1
        report = json.loads(runs[-1].read_text())
        for row in report["results"]:
            if row["drifted"]:
                print(f"{row['task_signature']}\t{','.join(row['kinds'])}")
        return 0

    since = datetime.now(timezone.utc) - parse_window(args.window)
    tasks = sample_tasks(args.sample, since)

    results = []
    for task in tasks:
        golden = golden_trace(task["task_id"])
        if golden is None:
            results.append({"task_id": task["task_id"], "task_signature": task["task_signature"],
                            "status": "no_golden", "drifted": False, "kinds": []})
            continue
        actual = reexecute(task)
        d = diff_trace(golden, actual)
        results.append({"task_id": task["task_id"], "task_signature": task["task_signature"],
                        "status": "ok", **d})

    report = {
        "date": datetime.now(timezone.utc).date().isoformat(),
        "window": args.window,
        "sampled": len(tasks),
        "drifted": sum(1 for r in results if r["drifted"]),
        "results": results,
    }
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORT_DIR / f"replay_{report['date']}.json"
    out_path.write_text(json.dumps(report, indent=2))
    print(f"wrote {out_path}: {report['drifted']}/{len(tasks)} drifted")
    return 1 if report["drifted"] else 0


if __name__ == "__main__":
    sys.exit(main())