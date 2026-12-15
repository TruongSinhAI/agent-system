# Definition of Done

## Rule: DoD gate (must be satisfied before any task is marked `success`)

A task may be marked successful only when **all** of the following hold:

1. **Objective verifiably met.** The stated objective is confirmed by an automated check — an assertion, a zero exit code, schema validation, or diff inspection. Absence of an exception is **not** sufficient evidence of success.
2. **Duration bound.** Elapsed duration is under **2x the median duration** for that task's `signature`; or, if it exceeds 2x, the overrun is recorded in the trace with an explicit reason.
3. **Token spend logged.** Token consumption for the task is recorded in the trace.
4. **KB feedback.**
   - If the task matched an existing KB `pattern_signature`, that entry's `success_count` is incremented.
   - Otherwise, a new candidate pattern is queued for ingestion.

## Rule: Slow-success flag

Any task whose duration exceeds **3x the median duration** for its `signature` is flagged `needs_review`, **even when it succeeds**. The flag is set in addition to, not instead of, the DoD gate above.