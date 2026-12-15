```python
#!/usr/bin/env python3
"""
src/eval/canary.py -- deterministic synthetic canary suite for the eval harness.

WHAT THIS IS
------------
A small, dependency-free, *known-answer* test suite that runs against the same
plumbing the production eval path uses (fixture parsing, arithmetic chains, an
in-process mock HTTP API, and multi-step plan execution).  Every canary has a
hard-coded expected answer, so a run is either a pass or a loud failure -- there
is no fuzzy judging, no model in the loop, and no network access.

The canaries exist to answer one question quickly and cheaply:

    "Is the eval substrate still healthy, and has it started to get slow or
     expensive?"

Each execution appends one JSONL record per canary, plus one run-summary
record, to ``metrics/canary_history.jsonl``.  From that history we can render
pass/fail state, latency p50/p95, and token cost per task type, and we can
detect regressions (hard failure, latency drift, token drift, or a canary that
has simply vanished from the registry).

USAGE
-----
    canary run                      # one-shot run of the whole suite
    canary run --schedule           # blocking daemon loop (see --interval)
    canary run --interval 900       # used with --schedule
    canary report                   # 14-day trend, human readable
    canary report --days 30 --json  # machine readable trend
    canary list                     # registry dump
    canary baseline write           # freeze current stats as the regression floor
    canary baseline show

Environment
-----------
    CANARY_ROOT            repo root override (default: inferred from __file__)
    CANARY_METRICS         metrics file override
    CANARY_ALERT_WEBHOOK   if set, alerts are POSTed as JSON (Slack-compatible)
    CANARY_ALERT_LEVEL     minimum level to post remotely: info|warn|fail
    CANARY_SCHEDULER       optional cron-ish expression hook, e.g. a systemd
                           timer or an external cron calling `canary run`.
                           This module never depends on a scheduler being
                           present; `--schedule` is the fallback loop.

Exit codes
----------
   