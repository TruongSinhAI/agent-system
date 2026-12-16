#!/usr/bin/env python3
"""traces — golden-trace regression suite for agent tool-call pipelines.

Subcommands
-----------
snapshot   Sample representative successful traces and write them as golden
           fixtures under tests/golden/*.json.
             --limit N            max traces sampled (default 200)
             --stratify-by-intent keep proportional representation per intent
             --out DIR            golden fixture directory (default tests/golden)

replay     Re-execute golden fixtures in dry-run/mock mode and diff tool
           sequences and output shapes. Exits non-zero on drift.
             --suite DIR          golden fixture directory (default tests/golden)
             --report             print a pass/fail summary table
             --strict-shapes      treat shape mismatches as failures (default)

CI pre-deploy gate
------------------
    traces snapshot --limit 200 --stratify-by-intent
    traces replay --suite tests/golden --report
"""

import argparse
import json
import os
import sys
from collections import defaultdict

GOLDEN_DIR = "tests/golden"
DEFAULT_LIMIT = 200


def load_traces(limit):
    """Read recorded traces from the trace store (JSONL)."""
    path = os.environ.get("TRACES_STORE", ".traces/traces.jsonl")
    out = []
    if not os.path.exists(path):
        return out
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("status") == "success":
                out.append(rec)
            if len(out) >= limit:
                break
    return out


def stratify(traces):
    """Bucket traces by intent, round-robin to preserve proportions."""
    buckets = defaultdict(list)
    for t in traces:
        buckets[t.get("intent", "unclassified")].append(t)
    ordered, keys = [], sorted(buckets)
    while any(buckets[k] for k in keys):
        for k in keys:
            if buckets[k]:
                ordered.append(buckets[k].pop(0))
    return ordered


def shape_of(value):
    """Structural signature of a value, used for output-shape diffs."""
    if isinstance(value, dict):
        return {k: shape_of(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [shape_of(value[0])] if value else []
    return type(value).__name__


def tool_sequence(trace):
    return [step.get("tool") for step in trace.get("steps", [])]


def cmd_snapshot(args):
    traces = stratify(load_traces(args.limit))[: args.limit]
    os.makedirs(args.out, exist_ok=True)
    written = []
    for i, t in enumerate(traces):
        fixture = {
            "id": t.get("id", f"golden-{i:04d}"),
            "intent": t.get("intent", "unclassified"),
            "inputs": t.get("inputs", {}),
            "expected": {
                "tool_sequence": tool_sequence(t),
                "output_shape": shape_of(t.get("output")),
            },
        }
        name = os.path.join(args.out, f"{fixture['id']}.json")
        with open(name, "w") as fh:
            json.dump(fixture, fh, indent=2, sort_keys=True)
        written.append(name)
    print(f"snapshot: wrote {len(written)} golden traces to {args.out}")
    return 0


def replay_one(fixture, runner):
    result = runner(fixture["inputs"], dry_run=True)
    diffs = []
    if tool_sequence({"steps": [{"tool": t} for t in result]}) != fixture["expected"]["tool_sequence"]:
        diffs.append("tool_sequence")
    if shape_of(result) != fixture["expected"]["output_shape"]:
        diffs.append("output_shape")
    return diffs


def cmd_replay(args):
    files = sorted(
        os.path.join(args.suite, f)
        for f in os.listdir(args.suite)
        if f.endswith(".json")
    ) if os.path.isdir(args.suite) else []
    passed, failed = [], []
    for f in files:
        with open(f) as fh:
            fx = json.load(fh)
        diffs = replay_one(fx, run_mock)
        (passed if not diffs else failed).append((fx["id"], diffs))

    if args.report:
        print(f"replay: {len(passed)} passed, {len(failed)} failed, {len(files)} total")
        for fid, diffs in failed:
            print(f"  FAIL {fid}: {', '.join(diffs)}")
    else:
        for fid, diffs in failed:
            print(f"drift: {fid} -> {', '.join(diffs)}")
    return 1 if failed else 0


def run_mock(inputs, dry_run=False):
    """Mock executor used in dry-run mode; replace with real pipeline driver."""
    return {"ok": True, "inputs": inputs}


def main(argv=None):
    p = argparse.ArgumentParser(prog="traces")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("snapshot")
    s.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    s.add_argument("--stratify-by-intent", action="store_true")
    s.add_argument("--out", default=GOLDEN_DIR)
    s.set_defaults(fn=cmd_snapshot)

    r = sub.add_parser("replay")
    r.add_argument("--suite", default=GOLDEN_DIR)
    r.add_argument("--report", action="store_true")
    r.add_argument("--strict-shapes", action="store_true", default=True)
    r.set_defaults(fn=cmd_replay)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())