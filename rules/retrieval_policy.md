# Task Execution Protocol — Knowledge Base Retrieval & Coverage Gap Detection

## 1. Pre-Task Retrieval (mandatory)

Before any task is executed, the executor MUST perform a knowledge base lookup.

1. **Source:** `knowledge/base.jsonl`
2. **Lookup keys:** `task_type` AND `prompt_hash` (both must match; `prompt_hash` is the hash of the normalized task prompt).
3. **Procedure:**
   - Scan `knowledge/base.jsonl` for records whose `task_type` equals the incoming task's `task_type` and whose `prompt_hash` equals the incoming task's `prompt_hash`.
   - Evaluate the `confidence` field of each candidate record.
   - Select the highest-confidence candidate whose `confidence > 0.8`.
4. **On match (confidence > 0.8):**
   - Inject the matched record's `action_taken` into the task context as `kb_action_taken`.
   - Inject the matched record's `tags` into the task context as `kb_tags`.
   - Record `kb_hit: true` in the task record.
   - Record `kb_match_ref` as the identifier/line reference of the matched record, and `kb_confidence` as the matched confidence value.
5. **On no match:**
   - No injection occurs; the task context contains no `kb_action_taken` or `kb_tags`.
   - Record `kb_miss: true` in the task record.

Retrieval is not optional and may not be skipped, cached across differing `prompt_hash` values, or deferred to post-execution.

## 2. Task Record Fields

Every task record MUST carry exactly one of the following, never both:

- `kb_hit: true` — a matching record with `confidence > 0.8` was found and injected.
- `kb_miss: true` — no matching record with `confidence > 0.8` exists.

## 3. Inverse Rule

If no record in `knowledge/base.jsonl` matches on both `task_type` and `prompt_hash` with `confidence > 0.8`, then `kb_miss: true` MUST be set. A task record with neither `kb_hit` nor `kb_miss` is invalid and MUST be rejected at write time.

## 4. Weekly Coverage Gap Job

- **Schedule:** weekly.
- **Input:** all task records flagged `kb_miss: true`.
- **Procedure:**
  1. Group `kb_miss` task records by `task_type`.
  2. Compute the count per `task_type`.
  3. Emit every `task_type` whose count is `>= 5`.
  4. Flag each such `task_type` as a **coverage gap**.
- **Output:** a coverage-gap list containing `task_type`, `miss_count`, and the flag `coverage_gap: true`, written to the weekly report.
- **Purpose:** `task_type` values that repeatedly miss the knowledge base indicate knowledge base coverage gaps requiring new entries.