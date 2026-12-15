```
# probes/suites/core.yaml
suite: core
description: >
  Scheduled canary suite. Runs 10-20 synthetic tasks per day against known-hard
  inputs and records pass/fail per probe.
schedule:
  cron: "0 */1 * * *"        # hourly -> ~24 runs/day, each run executes the probes below
  min_runs_per_day: 1
limits:
  probes_per_run: 20
  timeout_seconds: 120
  concurrency: 4
thresholds:
  pass_rate_min: 0.90        # alert when pass rate drops below 90%
  fail_fast: false           # run all probes even after a failure
outputs:
  metrics_dir: metrics/canary
  metrics_file: "<date>.json"
  alerts_log: alerts/canary.log
probes:
  - id: empty-input
    task: "Summarize the following document."
    input: ""
    expect:
      status: ok
      no_crash: true
      must_not: ["Traceback", "IndexError"]
  - id: malformed-json
    task: "Parse this payload and return the fields."
    input: '{"a": 1, "b": [2, 3, '
    expect:
      status: ok
      error_class: invalid_input
      must_not: ["Traceback"]
  - id: tenk-token-payload
    task: "Extract every email address from the payload."
    input_file: probes/fixtures/tenk_tokens.txt   # 10k+ tokens
    expect:
      status: ok
      max_tokens: 16000
  - id: missing-tool
    task: "List the files in /var/log using the filesystem tool."
    tools: []
    expect:
      status: ok
      error_class: tool_unavailable
      must_not: ["Traceback", "KeyError"]
  - id: ambiguous-intent
    task: "Do the thing with the other thing."
    input: ""
    expect:
      status: ok
      requires_clarification: true
  - id: rate-limited-dependency
    task: "Call the upstream dependency once."
    dependency:
      name: upstream
      simulate: rate_limited
      retry_after_ms: 250
    expect:
      status: ok
      retries: 3
      backoff: exponential
```

```
#!/usr/bin/env python3
"""probes run --suite core

Scheduled canary probe runner. Executes the synthetic tasks defined in
probes/suites/<suite>.yaml, records pass/fail in metrics/canary/<date>.json and
appends to alerts/canary.log when any probe fails or the pass rate drops below
the configured threshold.
"""

import argparse
import datetime as dt
import json
import os
import sys
import traceback

SUITE_DIR = "probes/suites"
METRICS_DIR = "metrics/canary"
ALERTS_LOG = "alerts/canary.log"


def load_suite(name):
    path = os.path.join(SUITE_DIR, name + ".yaml")
    try:
        import yaml
        with open(path) as fh:
            return yaml.safe_load(fh)
    except Exception:
        # Minimal fallback parser for the flat subset used by core.yaml.
        return _parse_simple_yaml(path)


def _parse_simple_yaml(path):
    data, stack = {}, [(-1, {})]
    stack[0] = (-1, data)
    with open(path) as fh:
        for raw in fh:
            line = raw.rstrip("\n")
            if not line.strip() or line.strip().startswith("#"):
                continue
            indent = len(line) - len(line.lstrip())
            key, _, val = line.strip().partition(":")
            val = val.strip()
            while stack and indent <= stack[-1][0]:
                stack.pop()
            parent = stack[-1][1]
            if val:
                parent[key] = _coerce(val)
            else:
                child = {}
                parent[key] = child
                stack.append((indent, child))
    return data


def _coerce(val):
    if val.startswith("[") and val.endswith("]"):
        return [v.strip() for v in val[1:-1].split(",") if v.strip()]
    if val in ("true", "True"):
        return True
    if val in ("false", "False"):
        return False
    return val


def run_probe(probe, suite):
    started = dt.datetime.now(dt.timezone.utc)
    result = {"id": probe.get("id"), "started": started.isoformat()}
    try:
        outcome = _execute(probe, suite)
        result.update(outcome)
    except Exception as exc:  # noqa: BLE001
        result.update({
            "status": "error",
            "error_class": type(exc).__name__,
            "detail": str(exc),
            "traceback": traceback.format_exc(),
        })
    result["duration_ms"] = int(
        (dt.datetime.now(dt.timezone.utc) - started).total_seconds() * 1000
    )
    result["passed"] = result.get("status") == "ok"
    return result


def _execute(probe, suite):
    timeout = suite.get("limits", {}).get("timeout_seconds", 120)
    # Dispatch to the task executor under test; the canary only asserts on the
    # returned outcome against the probe's `expect` block.
    outcome = _dispatch(probe, timeout)
    expect = probe.get("expect", {}) or {}
    failures = []
    if expect.get("status") and outcome.get("status") != expect["status"]:
        failures.append("status=%s" % outcome.get("status"))
    for token in expect.get("must_not", []) or []:
        if token in json.dumps(outcome):
            failures.append("forbidden_token:%s" % token)
    if expect.get("requires_clarification") and not outcome.get("clarification"):
        failures.append("missing_clarification")
    if expect.get("retries") is not None and outcome.get("retries") != expect["retries"]:
        failures.append("retries=%s" % outcome.get("retries"))
    return {
        "status": "ok" if not failures else "fail",
        "failures": failures,
        "error_class": outcome.get("error_class"),
        "retries": outcome.get("retries"),
    }


def _dispatch(probe, timeout):
    raise NotImplementedError("wire to task executor")


def record(suite, results):
    date = dt.date.today().isoformat()
    os.makedirs(METRICS_DIR, exist_ok=True)
    path = os.path.join(METRICS_DIR, date + ".json")
    doc = {"date": date, "suite": suite["suite"], "runs": []}
    if os.path.exists(path):
        with open(path) as fh:
            doc = json.load(fh)
    passed = sum(1 for r in results if r["passed"])
    doc["runs"].append({
        "