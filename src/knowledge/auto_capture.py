Post-task reflection hook.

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

1. extracts the task record -- ``task_type``, ``inputs_hash``,
   ``approach_taken``, ``tools_used``, ``duration_s`` and
   ``output_quality_score``;
2. builds a *task signature* from the normalized
   ``(task_type, inputs_hash, approach_taken)`` triple and embeds it;
3. searches the knowledge base for an entry whose signature embedding is at
   least ``0.88`` cosine-similar to the new one;
4. upserts a structured entry with the schema below, keyed by that signature.

Entry shape -- ``knowledge/entries/<signature_hash>.json``::

    {
      "id":            "cap_01HZ8Y...",
      "signature":     "<normalized task signature>",
      "approach":      "<winning approach or prompt fragment>",
      "evidence_refs": ["task_9f2c1e", "run_4ab21c"],
      "success_count": 1,
      "last_used":     "2024-05-01T12:00:00Z",
      "confidence":    0.62
    }

Upsert semantics:

* a signature at or above the ``0.88`` similarity threshold matches an existing
  entry, which is updated in place -- ``success_count`` is incremented,
  ``last_used`` is refreshed to the completion timestamp, ``evidence_refs``
  gains the new task/run reference, and ``confidence`` is nudged upward;
* no match means a new entry is appended with ``success_count = 1`` and the
  initial confidence for a single observation.

Because the match is made on embedding similarity of the task signature rather
than on an exact hash, 300 tasks executed in a day collapse into a small number
of reusable patterns instead of 300 near-identical rows. ``approach`` and
``evidence_refs`` are what make each surviving pattern actionable: the approach
is the fragment that worked, and the refs point back at the runs that proved it.

Wiring
^^^^^^

The hook is registered as a callback in the task runner's completion path, so
nothing else needs to call it. Dispatch is non-blocking: the capture runs on a
background thread and the runner waits at most ``200`` ms for it. If the write
does not finish inside that budget the capture is abandoned (the entry is
dropped, never half-written) and the task completion returns immediately, so
the hook never degrades throughput. Failures are logged and swallowed -- a
broken knowledge base cannot fail a task.

Example::

    from knowledge.capture import attach_to_executor

    attach_to_executor(
        executor,
        similarity_threshold=0.88,
        timeout_ms=200,
    )

    # Later, at completion, the runner calls the hook on a background thread:
    #   extract(task_type, inputs_hash, approach_taken, tools_used,
    #           duration_s, output_quality_score)
    #   embed signature -> match at >= 0.88 -> upsert, else append.

Episodic memory writer
----------------------

:func:`attach_episodic_memory_writer` installs a second completion hook that
persists *episodic* knowledge: one compact JSON line per notable task, written
to ``data/knowledge/entries.jsonl`` alongside a tag index at
``data/knowledge/tag_index.json``.

The writer runs at task completion and appends an entry only when the task
meets at least one capture criterion:

* ``duration_s`` exceeds the p95 of recent task durations (slower than usual --
  worth recording what made it slow),
* ``retry_count > 0`` (the first attempt did not hold),
* ``validation_score < 7`` (output needed rework), or
* ``task_type`` has not been seen in the last 30 entries (novel task type).

Routine, fast, first-try, well-scoring tasks are skipped so the log stays
biased toward informative episodes.

Entry shape --