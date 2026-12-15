# Task Execution & Verification Specification

## 1. Purpose

Defines how a task is dispatched, how its completion is judged, and how the resulting
metrics are aggregated. The central rule of this revision:

> **A task is not successful because an agent said so. A task is successful because an
> independent check observed the intended effect.**

Self-declared status from the executing agent is retained as a *claim*, never as a
*result*. Every claim is subjected to post-condition verification.

---

## 2. Task record schema

```jsonc
{
  "task_id": "string",
  "description": "string",
  "agent": "string",

  // --- declared before dispatch, by the planner (NOT the executor) ---
  "expected_output": {
    "schema": "object | array | string | number | boolean | null",
    "required_fields": ["string"],
    "side_effects": [
      {
        "kind": "file_exists | file_content | api_status | db_row_count | metric_delta",
        "target": "string",
        "assertion": "string"
      }
    ]
  },

  // --- filled by the executor ---
  "agent_reported": {
    "status": "success | failure | partial",
    "output": "any",
    "message": "string"
  },

  // --- filled by the verifier ---
  "verification": {
    "verified": "true | false | unverifiable",
    "checks": [
      { "name": "schema",        "result": "pass | fail | skip", "detail": "string" },
      { "name": "side_effect",   "result": "pass | fail | skip", "detail": "string" },
      { "name": "timeout_guard", "result": "pass | fail | skip", "detail": "string" }
    ],
    "elapsed_ms": "number",
    "verified_at": "ISO-8601 timestamp"
  }
}
```

`verified` is written by the verification step **only**. The executor has no write
access to this field.

---

## 3. Execution pipeline

```
plan → dispatch → agent runs → agent reports → [VERIFY] → record → aggregate
                                                   ↑
                                        runs after EVERY report,
                                        including every "success"
```

Verification is unconditional. There is no fast path, no trusted-agent exemption,
and no "success implies verified" shortcut.

---

## 4. Post-condition verification

The verifier performs three checks, in order. The first hard failure short-circuits
the remaining checks but is still recorded.

### 4.1 Check 1 — Expected-output schema

The agent's returned `output` is validated against `expected_output.schema` declared
at plan time.

- Validate type, required fields, and field types.
- Reject empty-string / null / whitespace-only payloads unless the schema permits them.
- A payload that parses but is missing a required field is a **fail**, not a partial pass.

Result: `pass` | `fail` | `skip` (no schema was declared — see §5).

### 4.2 Check 2 — Side-effect confirmation

The declared side effect is observed directly, independent of the agent.

| Kind | Confirmation method | Pass condition |
|---|---|---|
| `file_exists` | stat the path | file present and size > 0 |
| `file_content` | read + match | declared assertion matches |
| `api_status` | re-issue the request | HTTP 200 (or declared 2xx) |
| `db_row_count` | `SELECT COUNT(*)` before/after | count changed by the declared delta |
| `metric_delta` | read counter | counter moved by the declared delta |

Side effects are **pre-snapshotted before dispatch** wherever a "before" value is
needed, so the comparison cannot be reconstructed from the agent's own account.

Result: `pass` | `fail` | `skip` (task declared no side effects — see §5).

### 4.3 Check 3 — Timeout guard

Verification runs under a hard **30-second** budget.

- The budget covers all three checks combined, not each individually.
- On expiry, verification aborts immediately. Any check not yet run is marked `skip`.
- An expired guard is **never** treated as a pass. It yields `unverifiable` unless a
  prior check already hard-failed, in which case the verdict is `false`.
- The guard is enforced by the verifier's own clock, not by the agent's runtime.

Result: `pass` | `fail` | `skip`.

---

## 5. Verdict rules

| Condition | `verified` |
|---|---|
| Schema `pass` **and** side-effect `pass` **and** guard `pass` | `true` |
| Any check `fail` | `false` |
| No schema declared **and** no side effect declared | `unverifiable` |
| Guard expired before any check could conclude | `unverifiable` |
| Target environment unreachable (file store / API / DB down) | `unverifiable` |
| Agent reported failure | `false` (no verification run; claim is negative) |

`unverifiable` means *the system could not check*, not *the system checked and it
was fine*. It is a distinct epistemic state and is never collapsed into either
neighbouring verdict.

---

## 6. Recording

Every task carries two independent flags. Neither overwrites the other.

```jsonc
{
  "success": true,              // agent's self-declared status, unmodified
  "verified": true,             // independent post-condition verdict
  "task_id": "T-0417"
}
```

All four combinations are legal and must be stored:

| `success` | `verified` | Interpretation |
|---|---|---|
| true | true | Confirmed good |
| true | false | Agent claimed success; effect not observed |
| true | unverifiable | Agent claimed success; not checkable |
| false | false | Agent claimed failure |

`success` is never rewritten on the basis of a verification failure. The discrepancy
between the two flags is itself the signal that the reporting agent is unreliable.

---

## 7. Aggregation

Success rate is computed over verified tasks only. `unverifiable` tasks are excluded
from the numerator **and** the denominator, and reported separately.

```
verified_rate  = count(verified == true)
                 / count(verified == true) + count(verified == false)

unverified_rate = count(verified == "unverifiable") / count(all tasks)

claimed_rate   = count(success == true) / count(all tasks)
```

A run reports three numbers, never one:

```
Run T-0417..T-0500  (94 tasks)
  verified_rate     : 78.4%   (62 verified / 79 checkable)
  unverifiable_rate : 16.0%   (15 tasks — no checkable post-condition)
  claimed_rate      : 96.8%   (91 tasks self-reported success)
  contradictions    : 29     (success=true, verified=false)
```

Folding `unverifiable` into the success rate is prohibited: it would let an
uncheckable task inflate the score it should be excluded from.

---

## 8. Consequences

- **Planning is now accountable.** A task with no declared schema and no declared side
  effect will surface as `unverifiable` and drive the unverified rate up. This is the
  intended pressure toward checkable task definitions.
- **Timeouts are visible.** A 30-second guard expiry appears as `unverifiable` with a
  `timeout_guard: skip` entry, distinguishable from "no post-condition declared."
- **Agent trust is earned per task, not granted per agent.** Persistent
  `success=true, verified=false` patterns for a given agent are a reliability defect
  to be investigated, not noise to be averaged away.