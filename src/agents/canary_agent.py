#!/usr/bin/env python3
"""
canary_agent.py — Scheduled canary / chaos probe for the failure-detection path.

Purpose
-------
Failure-detection code is the one part of a system that rarely gets exercised
in production: it only runs when something is already broken.  This module
periodically *injects* known-bad synthetic tasks so the detection path is
validated continuously rather than assumed.

Every run (default: every 30 minutes) injects synthetic tasks whose inputs are
guaranteed to fail in a specific, known way:

  * missing file            -> FileNotFoundError        (class: missing_file)
  * malformed JSON payload  -> json.JSONDecodeError     (class: malformed_json)
  * tool timeout            -> ToolTimeoutError         (class: tool_timeout)
  * permission-denied path  -> PermissionError          (class: permission_denied)

For each injected task we assert that the system under test (SUT) reports a
failure *and* that it reports the correct error class.  Results are appended to
``canary_log.jsonl`` (one JSON object per probe, plus one run-summary object).
A ``detection_health`` widget is rendered showing true-positive /
false-negative counts, and an alert fires when any injected failure is recorded
as a success (false negative) on 2 consecutive runs.

CanaryAgent
-----------
On top of the failure-class probes, ``CanaryAgent`` runs on a 30 minute cron
cadence and executes a curated suite of 10-20 low-risk synthetic tasks that
span *every registered task type*.  Each task type is exercised across four
scenarios:

  * happy_path      - well-formed input, must succeed
  * empty_input     - empty / blank payload, must fail cleanly
  * malformed_input - structurally invalid payload, must fail cleanly
  * known_hard      - adversarial but low-risk case, must not hang or leak

Every run writes one JSONL record per task (with per-task latency, token cost
and pass/fail) plus a single run-summary record to ``metrics/canary.jsonl``.

An alert is emitted when any of the following holds for a run:

  * any canary task fails
  * run p95 latency   > 2.0x