#!/usr/bin/env python3
"""
canary_agent.py — Scheduled probe / canary agent for the task-execution path.

Purpose
-------
The happy path is the only part of a system that is exercised on every deploy,
so a silently broken executor (wrong parser, dead HTTP client, revoked DB
grant, missing tool binary) can go unnoticed until a real user hits it.
This module *proves* liveness instead of assuming it: on a fixed cadence it
runs a small, deterministic suite of known-good synthetic tasks and compares
each result against a hard-coded expected value.

Cadence
-------
The probe agent runs on a 15 minute cron.  Every run executes the complete
fixed suite (10-15 probes, see below) exactly once, in registration order.

Probe suite
-----------
One probe per registered ``task_type``, plus a couple of variants where a
type has more than one code path.  Every probe carries a stable ``probe_id``
and a hard-coded ``expected`` value; there is no dynamic or model-derived
expectation anywhere in this module, so a mismatch is unambiguous.

  probe_id            task_type    scenario
  ------------------  ------------ ------------------------------------------------
  probe.file.write    file I/O     write 64 KiB round-trip to shadow scratch dir
  probe.file.read     file I/O     read back the same blob, hash must match
  probe.http.fetch    HTTP fetch   GET a canned fixture, assert status + body hash
  probe.http.head     HTTP fetch   HEAD the fixture, assert headers subset
  probe.db.write      DB read/wr   insert one row into the shadow table
  probe.db.read       DB read/wr   select that row, assert column values
  probe.tool.invoke   tool inv.    call the echo tool with a fixed argument vector
  probe.tool.missing  tool inv.    call an unregistered tool, assert typed error
  probe.parse.json    parsing      parse a canonical JSON document
  probe.parse.csv     parsing      parse a 3-row CSV fixture, assert row tuple
  probe.parse.date    parsing      parse an ISO-8601 timestamp, assert epoch

Each probe record stores: ``probe_id``, ``task_type``, ``started_at``,
``duration_ms``, ``status`` (``pass`` / ``fail`` / ``error``), the
``expected``/``actual`` pair when they differ, and the run id.  Records are
appended to ``metrics/probes.jsonl`` (one JSON object per probe, plus one
run-summary object carrying pass rate and per-task-type rollup).

Shadow namespace
----------------
Probes execute in a shadow namespace so they can never touch production data:

  * a dedicated ``shadow:`` prefix is prepended to every table, key and topic
  * file probes write under ``$CANARY_SCRATCH`` (default ``.canary/scratch``)
  * HTTP probes are pinned to the local fixture server, never a live origin
  * writes are tagged ``{"shadow": true}`` and reaped after 24 h by the janitor
  * the executor refuses to run a probe whose probe_id is not allow-listed as
    shadow-safe; a non-shadow-safe probe is skipped and counted as ``skipped``

Failure reporting
-----------------
On any mismatch (or probe exception) a ``PROBE_FAILED`` event is raised
carrying:

  * ``probe_id``            - the failing probe's stable identifier
  * ``task_type``           - the registered task type it exercises
  * ``expected`` / ``actual`` - the compared values
  * ``diff``                - a unified, human-readable expected-vs-actual diff
  * ``last_successes``      - the timestamps of the 3 most recent *successful*
                              probes for that same ``probe_id``, so an operator
                              can bound how long the path has been healthy
  * ``run_id`` / ``started_at`` - correlation back to the run-summary record

The event is emitted once per failing probe and once more as a run-level
rollup.  A probe that fails on 3 consecutive runs is escalated to ``critical``
and the run-summary record is marked ``degraded``.

CLI
---
``probes status`` prints the current probe posture:

  * per-probe last-run status, last-success timestamp and consecutive-failure
    count
  * unresolved ``PROBE_FAILED`` events with their diffs and last-3-success list
  * suite pass rate over the trailing 24 h
  * exit code 0 when green, 1 when amber, 2 when any task type is red

``probes run [--only <probe_id>]`` forces an out-of-band run (still shadow-only).

Dashboard
---------
An ``uptime`` strip renders one cell per registered task type, coloured from
the trailing run history:

  * green  - last N runs all passed for that task type
  * amber  - the most recent run had a failure that has since recovered, or the
             probe is stale (no successful run within 2x the 15 minute cadence)
  * red    - an unresolved ``PROBE_FAILED`` is open, or the task type has failed
             on 3 consecutive runs

Each cell shows the task type, the probe count behind it, the last-success
age, and a tooltip listing open ``PROBE_FAILED`` events.

CanaryAgent
-----------
``CanaryAgent`` is the scheduled runner for the *core* suite: a fixed set of
12 representative tasks, one per major ``task_type`` (plus two variants for
the types that have more than one code path).  It is invoked by the scheduler
as::

    system canary run --suite core

Every canary asserts three things about its own result and nothing else:

  * ``expected_schema`` - the output must match a hard-coded JSON-schema-shaped
    description (required keys, key types, and an optional value predicate)
  * ``max_duration_ms`` - wall-clock execution must stay under the budget
  * ``max_tool_calls``  - the executor must not have exceeded the tool-call
    budget for that task type

A canary that violates any of the three is a failure.  Failures are