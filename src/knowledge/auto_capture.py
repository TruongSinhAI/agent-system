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

1. extracts the task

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

Entry shape -- one JSON object per line in ``data/knowledge/entries.jsonl``::

    {
      "id":               "ep_01HZ8Y...",
      "ts":               "2024-05-01T12:00:00Z",
      "task_type":        "sql.generate",
      "prompt_hash":      "<sha256[:16] of the normalized prompt>",
      "strategy_used":    "retrieve-then-compose",
      "tools_used":       ["sql.lint", "db.explain"],
      "outcome":          "success" | "partial" | "failure",
      "score":            0.82,
      "reusable_insight": "<<= 200 chars, truncated on write>",
      "tags":             ["slow", "retried", "sql"]
    }

Field notes:

* ``id`` -- ``ep_`` prefix plus a ULID, monotonically ordered with ``ts``.
* ``ts`` -- UTC ISO-8601 timestamp taken at completion.
* ``prompt_hash`` -- hash of the normalized prompt; used with ``task_type`` as
  the deduplication key.
* ``strategy_used`` -- the winning strategy label chosen by the planner.
* ``tools_used`` -- ordered list of tools invoked during the task.
* ``score`` -- validation/quality score in ``[0.0, 1.0]``.
* ``reusable_insight`` -- hard-capped at 200 characters; longer text is
  truncated (never expanded) before write.
* ``tags`` -- derived from which capture criteria fired (``slow``, ``retried``,
  ``low_score``, ``novel_task_type``) plus the ``task_type`` itself.

Deduplication
^^^^^^^^^^^^^

Episodes are deduplicated by the pair ``(task_type, prompt_hash)``. If an entry
with the same pair already exists in ``entries.jsonl`` it is *not* appended a
second time; instead the existing record is rewritten in place with the newest
``ts``, ``outcome``, ``score``, ``strategy_used``, ``tools_used`` and
``reusable_insight``, keeping the original ``id`` so references stay stable.
Rewrites are done with an atomic replace of the JSONL file, so a crash mid-write
cannot leave a torn line.

Tag index
^^^^^^^^^

``data/knowledge/tag_index.json`` maps each tag to the ids of the entries
carrying it::

    {
      "slow":            ["ep_01HZ8Y...", "ep_01HZ90..."],
      "retried":         ["ep_01HZ8Y..."],
      "sql.generate":    ["ep_01HZ8Y...", "ep_01HZ90...", "ep_01HZ91..."]
    }

The index is rebuilt incrementally on every append or rewrite and is safe to
regenerate from the JSONL with :func:`rebuild_tag_index` if it is missing or
corrupt.

Example::

    from knowledge.episodic import attach_episodic_memory_writer

    attach_episodic_memory_writer(
        executor,
        entries_path="data/knowledge/entries.jsonl",
        tag_index_path="data/knowledge/tag_index.json",
        p95_window=200,
        insight_max_chars=200,
    )

    # Later, at completion, the writer evaluates the criteria itself:
    #   duration_s > p95  OR  retry_count > 0  OR
    #   validation_score < 7  OR  task_type unseen in last 30 entries
    # and appends (or rewrites) the episode accordingly.