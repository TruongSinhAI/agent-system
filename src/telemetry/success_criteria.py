# Task Verification Policy

## Verdict Components

Every task is classified by the verifier into three independent components.
The binary success flag has been retired; a single pass/fail verdict no longer
describes a task.

| Component | Definition |
|-----------|------------|
| **executed** | No exception was raised. The task ran to completion, regardless of whether its output was ever inspected. |
| **verified** | An independent check passed — exit code 0, schema validation, or an assertion on the stated output. Absence of an error does not satisfy this. |
| **quality** | A 0-1 score from a cheap LLM judge assessing whether the output satisfies the request. Scored for every executed task; not a gate on `verified`. |

Composite verdicts derived from the components:

| Verdict | Condition |
|---------|-----------|
| **VERIFIED** | `executed` and `verified` are both true. |
| **SUSPECT** | `executed` is true and `verified` is false. |
| **FAILED** | An exception was raised, or the independent check ran and did not pass. |

## Rules

1. **`verified` requires an independent check.** A task may only be marked
   `verified` when an exit code, schema validation, or assertion on the stated
   output evaluates true. Silence is not verification.
2. **`executed` is not a claim about output.** A task that returns without
   raising an error is `executed` only. It must not be reported as successful
   on the strength of `executed` alone.
3. **`quality` never promotes a task to `verified`.** The LLM judge score is
   advisory and is reported alongside the verdict, never as a substitute for it.
4. **Every `executed` but not `verified` task is flagged.** Such tasks are
   appended to the suspect queue in `src/telemetry/suspect.py` with the task
   identifier, the reason the check did not run or did not pass, and the
   `quality` score.

## Metrics

```
success_rate     = verified_tasks / total_tasks
unverified_rate  = suspect_tasks / total_tasks
```

Where:

- `verified_tasks` = tasks with `verified` true
- `suspect_tasks` = tasks with `executed` true and `verified` false
- `total_tasks` = all tasks executed in the reporting window, including
  FAILED tasks

`success_rate` measures only independently checked outcomes. `unverified_rate`
is reported separately and must never be folded into `success_rate`: a high
`success_rate` with a high `unverified_rate` indicates unexamined risk, not
healthy output.

## Daily Reports

Daily reports must surface, at minimum:

- `success_rate` (percentage, with trend vs. prior day)
- `unverified_rate` (percentage, with trend vs. prior day)
- Task counts by verdict: VERIFIED, SUSPECT, FAILED
- Total task count
- Mean and distribution of `quality` scores, split by VERIFIED and SUSPECT
- Suspect queue depth carried over from `src/telemetry/suspect.py`

## Alerting

- **Alert if `unverified_rate` rises above 20%.**
- The alert must include the current `unverified_rate`, the threshold, the
  count of SUSPECT tasks, the dominant reason the independent check did not
  pass, and the mean `quality` score of the suspect set.
- An elevated `unverified_rate` blocks any claim of verified completion for the
  affected window until the suspect queue is triaged.