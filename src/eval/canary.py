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

The task corpus lives in ``config/canary_tasks.yaml``.  Each entry is a
known-hard input -- empty input, malformed payload, oversized payload,
dependency unavailable, ambiguous instruction -- paired with the outcome it must
produce and an assertion over the recorded result.  A run samples ``N`` tasks
per day (``--per-day``, default from the config header), executes them, appends
one JSONL record per task plus one run-summary record to
``data/canary_results.jsonl``, and prints a pass/fail matrix.

``canary diff`` compares the newest run against the one before it so that newly
broken task types surface immediately: any task that passed yesterday and fails
today is a *regression*, and the run exits non-zero with a loud banner.

USAGE
-----
    canary run                      # one-shot run of the whole suite
    canary run --per-day 12         # sample N tasks for today
    canary run --schedule           # blocking daemon loop (see --interval)
    canary run --interval 900       # used with --schedule
    canary run --no-matrix          # suppress the pass/fail matrix
    canary diff                     # newest run vs. previous run
    canary diff --against 3         # newest run vs. 3 runs back
    canary list                     # registry dump of config/canary_tasks.yaml
    canary report --days 14         # trend over the results file
    canary report --days 30 --json  # machine readable trend

Environment
-----------
    CANARY_ROOT            repo root override (default