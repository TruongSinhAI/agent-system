"""Post-task reflection hook.

Runs automatically after every completed task and writes a knowledge entry
that records *what was tried and what worked*, so later tasks can start from a
proven pattern instead of re-deriving one. No user action is required: the hook
is attached to the task executor's completion path and fires on every finish.

Entry shape -- ``knowledge/entries/<input_signature_hash>.json``::

    {
      "id":                     "refl_01HZ8Y...",
      "task_type":              "sql.generate",
      "pattern":                "<winning approach or prompt fragment>",
      "params":                 { "<normalized inputs/params>": ... },
      "outcome":                "success" | "partial" | "failure",
      "confidence":             0.0,
      "created_at":             "2024-05-01T12:00:00Z",
      "source_task_id":         "task_9f2c1e",
      "source":                 "task_run",
      "seen_count":             1,
      "input_signature":        "<normalized signature>",
      "input_signature_hash":   "<sha256[:16] of the normalized signature>",
      "resolved_steps":         [ ... ],
      "tool_sequence":          [ ... ],
      "duration_s":             12.5,
      "output_quality_score":   0.82
    }

Deduplication is by the hash of the normalized *input signature*: a repeated
signature updates the existing entry (merging params, bumping ``seen_count``
and nudging ``confidence`` upward) instead of piling up duplicates. The
task-type hash is retained as a secondary key so lookups by task type still
resolve to the newest entry for that task type.

On first use the store backfills the last 30 days of task logs, so a knowledge
base that currently holds 0 entries is seeded immediately without any manual
import step.

Post-task knowledge capture
---------------------------

On top of the reflection entry above, :func:`attach_to_executor` installs an
automatic capture hook on the task executor's completion callback. For every
successful task completion it:

1. extracts the task