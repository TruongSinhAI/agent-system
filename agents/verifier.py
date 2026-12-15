# Independent Verification Layer

Status: normative
Applies to: every task execution that reports `success: true`
Companion paths: `failures/quality_disagreements.jsonl`

---

## 1. Purpose

A task reporting `success` is a *self-report*. It is not evidence of correctness. This document defines an independent verification layer that executes **after** every task reports success and **before** the task result is accepted, propagated upstream, or used to trigger downstream dependents.

The layer answers one question: *did the work actually accomplish what was asked?*

Design constraints:

- The verifier must not share the executor's prompt, context window, or self-assessment reasoning.
- The verifier must not be able to mutate task output. It is read-only with respect to artifacts; it may only assert.
- Verification failure never deletes or rewrites the original `success` value. Both signals are preserved.
- Verification is fail-closed: an unverifiable claim is not a verified claim.

---

## 2. Core contract change: `success` vs `verified_success`

Two distinct booleans now exist on every task result. They are never conflated, never coerced into one another, and never substituted for each other in downstream logic.

| Field | Type | Meaning | Set by |
|---|---|---|---|
| `success` | bool | The executor believes it completed the task without raising. | Task executor |
| `verified_success` | bool | An independent verifier confirmed the task satisfied its stated goal **and** its declared contract **and** its declared post-conditions. | Verification layer |

Rules:

1. If `success == false`, verification is **skipped**. `verified_success` is set to `null` (not `false`), and `verification.status` is `"skipped_not_attempted"`. Do not log a disagreement for a task that already admitted failure.
2. If `success == true` and verification completes, `verified_success` is `true` only when **all three** checks pass.
3. If verification itself errors (verifier crash, timeout, missing tooling), `verified_success` is `false` and `verification.status` is `"verifier_error"`. An unverified result is not a verified result.
4. Downstream orchestration may gate on `verified_success`. It may **not** gate on `success` where correctness matters. `success` remains available for telemetry, retry accounting, and human triage.
5. `verified_success` is sticky: once written, it is only overwritten by a re-verification run, which appends a new record rather than mutating the prior one.

---

## 3. Task declaration requirements

For verification to be meaningful, tasks must declare what "done" means. These declarations become required fields on the task spec.

```yaml
task:
  id: string
  goal: string                  # the stated goal, in one sentence, plain language

  expected_output:
    type: "file" | "json" | "text" | "endpoint" | "db_change" | "none"
    schema: object              # optional JSON Schema; required when type == "json"
    path: string                # required when type == "file"
    content_type: string        # required when type == "endpoint"
    required_keys: [string]     # optional, cheap structural assertion

  post_conditions:
    - kind: "file_exists"
      path: string
      min_bytes: int            # optional, default 1
    - kind: "file_not_exists"
      path: string
    - kind: "endpoint_returns"
      url: string
      status: int               # e.g. 200
      method: string            # default GET
      body_contains: string     # optional
      timeout_ms: int           # default 5000
    - kind: "row_count_changed"
      table: string
      direction: "increased" | "decreased" | "changed"
      delta_min: int            # optional, default 1
      capture_window_ms: int    # default: task duration + 60000
    - kind: "command_succeeds"
      cmd: [string]
      exit_code: int            # default 0
    - kind: "artifact_valid"
      path: string
      validator: string         # named validator, e.g. "json", "sql_parse", "png"

  verify:
    enabled: bool               # default true; disabling requires a reason string
    budget_ms: int              # default 30000
    critique_prompt_version: string
```

A task with `verify.enabled: true` and an empty `post_conditions` list is legal but is flagged `post_conditions_declared: false` in the verification record. A task with no declared `expected_output.type` is rejected at scheduling time.

---

## 4. Check 1 — Output schema / contract validation

Validates the artifact against the task's declared `expected_output`. This is deterministic and cheap. It runs first because a contract failure makes the other checks moot.

Procedure:

1. Resolve the artifact named by `expected_output.path` (or the returned payload, for `type: json`).
2. If `type == "file"`: assert existence, assert `min_bytes`, assert readability, assert the declared validator parses it (`json`, `yaml`, `sql_parse`, `png`, `csv`, etc.).
3. If `type == "json"`: validate against `schema` when present; otherwise validate `required_keys` presence and top-level type. Use strict mode: unknown keys are a warning, not an error, unless `additionalProperties: false` is declared.
4. If `type == "text"`: assert non-empty, assert declared encoding, assert no unresolved template placeholders (`{{`, `}}`, `TODO`, `...`, `lorem ipsum`).
5. If `type == "endpoint"`: perform the HTTP assertion defined in Check 3 semantics.
6. If `type == "none"`: skip, record `contract: "not_applicable"`.
7. If `type == "db_change"`: defer entirely to Check 3; record `contract: "deferred_to_side_effects"`.

Result shape:

```json
{
  "check": "contract",
  "passed": true,
  "declared_type": "json",
  "errors": [],
  "warnings": ["unknown_key: legacy_id"],
  "duration_ms": 12
}
```

A contract failure is a **hard disagreement**: the executor said success, the artifact does not match the declared shape.

---

## 5. Check 2 — Lightweight self-critique pass

A separate, isolated prompt that has access to the *goal* and the *artifact*, but **not** to the executor's reasoning, not to the executor's `success` claim, and not to the executor's summary. The critic is told nothing about what the executor believed it did. This is the only defense against a confidently wrong executor.

The critic answers exactly one question, in exactly one format, and nothing else. No remediation advice, no praise, no rewrite, no next steps.

Critic prompt (versioned; `critique_prompt_version` is recorded on every run):

```
You are a verifier. You are not the author of this work.

STATED GOAL:
{task.goal}

ARTIFACT:
{artifact_excerpt}

Answer only whether this artifact satisfies the stated goal.

Respond in exactly this format, three lines, no preamble:

VERDICT: yes | no | uncertain
JUSTIFICATION: <one line, maximum 20 words>

Rules:
- "uncertain" is a valid and expected answer when you cannot tell from the artifact alone.
- Do not suggest improvements. Do not restate the artifact.
- If the artifact is empty, truncated, placeholder, or boilerplate, the answer is "no".
- Judge only the stated