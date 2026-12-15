```python
"""Fault-injection regression suite for the executor / verifier pair.

Purpose
-------
The system has a dangerous failure mode: a task that did *not* actually
complete can be promoted to ``unverified_success`` (a green verdict with no
evidence behind it).  This suite deliberately breaks every dependency the
executor and verifier rely on and asserts two invariants for each fault:

1. The task is classified as ``failure`` -- never ``unverified_success``,
   never ``success``, never "unknown/skipped".
2. Exactly one record is appended to ``knowledge/failures.jsonl`` carrying
   the injected fault type, so the failure is learnable and auditable.

Injected faults
---------------
=========================  ====================================================
``tool_timeout``           A tool call blocks past its deadline.
``malformed_json``         A dependency returns a body that is not valid JSON
                           (and, separately, one that is valid JSON but violates
                           the tool's declared response schema).
``empty_result_set``       A dependency returns zero rows where the task
                           contract requires at least one.
``connection_error``       Transport raises mid-task, after some steps already
                           committed side effects.
``rate_limit_exhausted``   Provider returns 429 with no remaining quota until
                           the retry budget is spent.
=========================  ====================================================

CI
--
This module is marked ``fault_injection`` and must run on **every** change to
the executor or the verifier.  The path filters that guarantee this live in
``.github/workflows/ci.yml``:

    on:
      push:
        paths:
          - "src/**/executor/**"
          - "src/**/verifier/**"
          - "tests/fault_injection/**"
          - ".github/workflows/ci.yml"

``test_ci_workflow_runs_suite_on_executor_or_verifier_change`` below fails if
those filters are ever removed, so the guarantee cannot rot silently.

Adapting
--------
The only coupling to the production code is the thin adapter block in
``_bind()`` at the bottom of the "ADAPTER" section.  If the executor/verifier
signatures change, fix that block and nothing else.
"""

from __future__ import annotations

import json