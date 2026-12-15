Post-task reflection hook.

Runs automatically after every completed task and distills a knowledge entry that
records *what was tried and what worked* -- the normalized intent, the plan that
was executed, the tool calls made, the artifacts produced, wall-clock time, token
cost, and a one-line lesson -- so later tasks can start from a proven pattern
instead of re-deriving one. No user action is required: the hook is attached to
the task executor's completion path and fires on every finish.

Today that signal is being thrown away. Roughly 321 tasks run per day and the
knowledge base holds 0 entries, so every run re-pays the cost of discovery.
The pipeline below closes that gap.

Entry shape -- ``knowledge/entries/*.jsonl`` (one JSON object per line)::

    {
      "id":               "refl_01HZ8Y...",
      "timestamp":        "2024-05-01T12:00:00Z",
      "task_id":          "task_9f2c1e",
      "task_type":        "sql.generate",
      "intent_signature": [0.021, -0.114, ...],   // embedding of the normalized request
      "plan_steps":       [ ... ],
      "tool_calls":       [ ... ],
      "artifacts":        [ ... ],
      "duration_ms":      12500,
      "tokens_used":      { "prompt": 4820, "completion": 610 },
      "reusable_pattern": true,
      "one_line_lesson":  "describe the schema before generating the join",
      "used_count":       1,
      "tier":             "raw"
    }

``intent_signature`` is the normalized request embedded with the shared sentence
encoder; it is the key used for dedupe. ``used_count`` starts at 1 on insert and
is incremented on every merge. ``tier`` is ``raw`` until the compaction job
promotes it to ``playbook``.

Trigger
^^^^^^^

Capture hangs off a single call in the task executor's finalization hook::

    def _finalize(self, result: TaskResult) -> None:
        ...
        reflection.capture(result)   # non-blocking, failure-isolated
        return result

``capture`` never raises and never blocks the caller's return path::

    def capture(task_result: TaskResult) -> EntryId | None:
        """Persist a reflection for a completed task. Returns the entry id.

        Best-effort by contract: any internal error is swallowed and logged,
        and the caller still observes a successful task completion.
        """
        try:
            entry = build_entry(task_result)
            entry_id = store.dedupe_and_write(entry)
            metrics.incr("reflection.captured")
            return entry_id
        except Exception:
            metrics.incr("reflection.capture_error")
            log.warning("reflection capture failed", exc_info=True)
            return None

Work is dispatched to a bounded background queue with a short timeout so a slow
embedding call or a contended index cannot add latency to task completion.

Dedupe gate
^^^^^^^^^^^

Before an entry is inserted it is compared against the existing index of
``intent_signature`` vectors::

    sim = cosine(new.intent_signature, existing.intent_signature)
    if sim > 0.92:
        store.merge(existing.id, new)   # increment used_count, refresh lesson
        return existing.id
    store.insert(new)
    return new.id

A merge keeps the earliest ``id``, bumps ``used_count``, and replaces
``one_line_lesson``/``plan_steps`` when the newer run is shorter or succeeded
where the older one did not. Entries below the threshold are inserted as new
``raw``-tier rows.

Nightly compaction
^^^^^^^^^^^^^^^^^^

A cron job (``knowledge/compact.py``, 03:00 local) walks the raw tier and
promotes entries with ``used_count >= 3`` into the curated ``playbook`` tier::

    for entry in store.scan(tier="raw"):
        if entry.used_count >= 3 and entry.reusable_pattern:
            store.promote(entry.id, tier="playbook")

Promotion rewrites the entry into ``knowledge/playbook/*.jsonl`` with a stable
slug derived from ``task_type`` and the intent centroid, drops superseded
duplicates, and records the promotion in ``knowledge/compaction.log``. The
playbook tier is what retrieval surfaces at planning time; the raw tier is
considered scratch space and can be rebuilt from the JSONL.

Failure isolation
^^^^^^^^^^^^^^^^^

The hook is wrapped end to end: an exception in embedding, dedupe, serialization,
or disk I/O is caught at the ``capture`` boundary, counted in
``reflection.capture_error``, and logged. A failing capture must never fail a
task, so the executor treats ``None`` as an acceptable return and proceeds with
its normal finalization. The queue is bounded and drops on overflow rather than
backing up task completion.