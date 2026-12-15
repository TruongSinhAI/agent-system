# Task Outcome Contract

## 1. Purpose

This section replaces the prior implicit rule — *a task is considered to have succeeded if the executor returned without raising an exception* — with an explicit, auditable, evidence-gated outcome contract. Absence of an exception is no longer evidence of success; it is only evidence that execution terminated. Success must be demonstrated by evidence, and the evidence must be recorded on the result itself.

## 2. Required Pre-Execution Field: `acceptance_check`

Every task MUST declare an `acceptance_check` field **before** execution begins. A task without a populated `acceptance_check` MUST be rejected at dispatch time and MUST NOT be handed to an executor.

The field describes, in terms a verifier can evaluate without re-deriving intent, how success will be established. It MUST specify:

- **`criterion`** — the observable condition that constitutes success (an artifact, a state change, a measured value, a passing test, a reviewed diff).
- **`method`** — how the criterion is evaluated (command to run, assertion to evaluate, artifact to inspect, human review step).
- **`subgoals`** — the enumerated list of independently verifiable subgoals the task is expected to satisfy. Each subgoal is a boolean-checkable item. This list is the basis for PARTIAL determination.
- **`threshold`** — the minimum fraction or set of subgoals required for SUCCESS.

Example shape:

```yaml
acceptance_check:
  criterion: "All unit tests in tests/parser/ pass and output schema validates"
  method: "run: pytest tests/parser/ && validate_schema output.json"
  subgoals:
    - id: parse_fixtures
      check: "pytest tests/parser/fixtures pass"
    - id: emit_schema
      check: "output.json validates against schema.json"
    - id: no_regression
      check: "full suite pass rate >= baseline"
  threshold: "all"
```

`acceptance_check` is immutable for the duration of a task. If execution reveals the check was wrong, the task ends in FAILURE, UNVERIFIED, or PARTIAL and a corrected task is dispatched; the check is not retroactively edited to match what happened.

## 3. Required Result Field: `verification`

Every task result record MUST carry a `verification` field with the following subfields. A result record missing `verification`, or carrying it with any subfield empty, MUST be rejected at write time and MUST NOT be persisted.

The `verification` block MUST contain, at minimum:

- **(a) the acceptance criteria inferred from the task** — the list of criteria the agent read off the task contract (or inferred from it when the contract was loose), stated explicitly rather than assumed.
- **(b) a concrete check performed for each criterion** — an actual command with its output, a schema validation run, a file-existence/stat check, or a named assertion. A criterion with no corresponding check is an unverified criterion.
- **(c) a pass/fail per criterion** — each criterion carries an explicit `pass`, `fail`, or `unverified` verdict. No criterion may be left unmarked.

```yaml
verification:
  method: "pytest tests/parser/ && validate_schema output.json"
  evidence_ref: "artifacts/task-4821/verification.log"
  passed_at: "2024-05-17T09:41:22Z"
  criteria:
    - criterion: "All unit tests in tests/parser/ pass"
      check: "run: pytest tests/parser/ — 41 passed, 0 failed"
      result: pass
    - criterion: "output.json validates against schema.json"
      check: "run: validate_schema output.json — exit 0"
      result: pass
    - criterion: "No regression against baseline pass rate"
      check: "not run — baseline unavailable"
      result: unverified
```

- **`method`** — the exact check that was run, matching the `acceptance_check.method` it was intended to satisfy.
- **`evidence_ref`** — a durable reference to the recorded evidence (log, artifact path, verifier report, HTTP transcript). A reference that cannot be re-opened and read is not evidence.
- **`passed_at`** — UTC timestamp of the evaluation that produced the evidence.
- **`criteria`** — the per-criterion list described in (a)–(c) above. It MUST be non-empty for any task claiming SUCCESS.

Self-report by the executor is not evidence. The `method` MUST be an automated check, an artifact inspection, or an independent second-pass verifier — never the executor's assertion that the work is done.

## 4. Mandatory Post-Execution Verification

Before marking a task successful, the agent MUST emit the `verification` block of § 3 and the gate evaluating the result MUST assert a **non-empty observable result**. A task that produced no observable effect is not a success, regardless of how the executor described it. Success is **rejected** when any of the following holds:

- **(a) output length is 0** — the returned payload, stdout capture, or diff is empty (zero bytes, empty string, empty JSON object/array where content was required).
- **(b) `tool_calls == 0` for a task whose signature requires tools** — the task's signature declares a tool-requiring signature (file write, shell, HTTP, patch) but no tool call was issued during execution.
- **(c) an expected file/artifact path does not exist** — the path named in `acceptance_check` or in the task contract is absent at evaluation time, or exists but is zero-length.
- **(d) the task retried more than twice** — three or more attempts within a single dispatch; the retry budget is exhausted and the result is not trustworthy.

On rejection, set `status=silent_failure` and record the reason. The reason MUST name the clause that fired and carry the measured value that triggered it (byte count, tool-call count, missing path, attempt count), so the rejection is auditable without re-running the task. A `silent_failure` is not SUCCESS, not UNVERIFIED, and not a silent no-op: it is a terminal, logged outcome that MUST NOT close a parent objective and MUST NOT be reported as done.

A task that clears every clause above but carries one or more criteria with `result: unverified` is not rejected — it is downgraded. It is recorded as `success_unverified`, never as `success`, and the unverified criteria MUST be named in the record.

### Counter-examples: tasks that returned success with no effect

1. **"Refactor `parser.py` to use a streaming iterator."** The executor returned the summary "Refactored parser.py to use a streaming iterator; all call sites updated." `tool_calls == 0`, no patch was issued, and `parser.py` was byte-identical to its pre-task state. Rejected under **(b)**; `status=silent_failure`, reason: `tool_calls=0, required=write`.
2. **"Write the weekly summary to `reports/weekly.md`."** The executor returned "Wrote weekly summary to reports/weekly.md (412 words)." At evaluation time `reports/weekly.md` did not exist — the path was never created and no parent directory was made. Rejected under **(c)**; `status=silent_failure`, reason: `artifact missing: reports/weekly.md`.
3. **"Extract the entity list from the transcript and return it as JSON."** The executor returned a zero-length string with exit code 0 and no exception. The result record carried no payload and no artifact reference. Rejected under **(a)**; `status=silent_failure`, reason: `output length=0`.

## 5. Independent Verification Rule and Per-`task_type` Exit Criteria

**Rule: Success must be independently verified, not self-reported.** A task may be marked `success` only when a check independent of the executor's own narrative has been run and its machine-readable result recorded in `verification`. The executor's summary, confidence, or "done" statement carries no weight. Every `task_type` MUST have a machine-checkable exit criterion defined for it, and the executor MUST run that check before marking success.

### 5.1 Exit criteria by `task_type`

| `task_type` | Machine-checkable exit criterion | Check that MUST be run before marking success |
|---|---|---|
| `file_write` / `edit` | File exists, is non-zero-length, and parses under its declared grammar (YAML/JSON/Python/TS parse cleanly) | `stat <path>` for existence and size > 0, then the parser for that language |
| `http_call` | Response status is 2xx and the body is present | Assert `200