Post-task knowledge-capture hook.

Runs automatically after every successful task completion and distills a knowledge entry that
records *what was tried and what worked* -- the task type, the normalized tool sequence, the
argument pattern, wall-clock latency, token cost, and a confidence score -- so later tasks can
start from a proven recipe instead of re-deriving one. No user action is required: the hook is
attached to the task executor's completion path and fires on every finish.

Today that signal is being thrown away. Roughly 321 tasks run per day and the knowledge base
holds 0 entries, so every run re-pays the cost of discovery. The pipeline below closes that gap.

Extraction
^^^^^^^^^^

On completion the hook pulls five fields out of the finished task -- ``task_type``,
``tool_sequence``, ``args_pattern``, ``duration``, ``token_cost`` -- and normalizes them into a
single structured record. Normalization lower-cases tool names, strips volatile arguments
(timestamps, ids, absolute paths), and sorts nothing: tool order is part of the signal.

Entry shape -- ``kb/entries/*.jsonl`` (one JSON object per line)::

    {
      "id":                "kb_01HZ8Y...",
      "task_type":         "sql.generate",
      "canonical_recipe":  {
        "tool_sequence":  ["schema.describe", "sql.generate", "sql.validate"],
        "args_pattern":   { "table": "<str>", "limit": "<int>" }
      },
      "tools_used":        ["schema.describe", "sql.generate", "sql.validate"],
      "avg_latency_ms":    12500,
      "avg_tokens":        5430,
      "success_count":     1,
      "last_used":         "2024-05-01T12:00:00Z",
      "confidence":        0.42
    }

``canonical_recipe`` is the replayable form of the run: the normalized tool sequence plus the
argument shape inferred from it. ``tools_used`` is the deduplicated set derived from that
sequence and is what retrieval surfaces at planning time. ``avg_latency_ms`` and ``avg_tokens``
are running means, ``success_count`` starts at 1 on insert, and ``confidence`` is derived from
``success_count`` and the observed failure ratio for the same ``task_type``.

Trigger
^^^^^^^

Capture hangs off a single call in the task lifecycle hook in ``src/core/executor.py``, exposed
as a ``post_completion`` callback so no operator wiring is needed::

    # src/core/executor.py
    def register_post_completion(self, callback: Callable[[TaskResult], None]) -> None:
        self._post_completion.append(callback)

    def _finalize(self, result: TaskResult) -> None:
        ...
        for callback in self._post_completion:
            callback(result)   # non-blocking, failure-isolated
        return result

The executor registers the hook at startup, and only successful completions reach it::

    def capture(task_result: TaskResult) -> EntryId | None:
        """Persist a knowledge record for a completed task. Returns the entry id.

        Best-effort by contract: any internal error is swallowed and logged,
        and the caller still observes a successful task completion.
        """
        try:
            if not task_result.succeeded:
                return None
            record = extract_record(task_result)
            entry_id = store.upsert(record)
            metrics.incr("kb.captured")
            return entry_id
        except Exception:
            metrics.incr("kb.capture_error")
            log.warning("knowledge capture failed", exc_info=True)
            return None

Work is dispatched to a bounded background queue with a short timeout so a slow normalization
step or a contended index cannot add latency to task completion.

Dedupe gate
^^^^^^^^^^^

Records are deduplicated by hashing the normalized tool sequence, so a repeated recipe bumps an
existing row instead of creating a duplicate::

    key = sha256(normalize(result.tool_sequence).encode()).hexdigest()
    existing = index.get(key)
    if existing is not None:
        store.bump(existing.id, result)   # success_count += 1, refresh averages, last_used
        return existing.id
    store.insert(build_record(result, key))
    return record.id

A bump keeps the earliest ``id``, increments ``success_count``, recomputes
``avg_latency_ms``/``avg_tokens`` as running means over the successful runs, moves ``last_used``
forward, and replaces ``canonical_recipe.args_pattern`` when the newer run is more specific.
Unseen hashes are inserted as new rows with ``success_count = 1``.

Nightly compaction
^^^^^^^^^^^^^^^^^^

A cron job (``kb/compact.py``, 03:00 local) walks the entry tier and promotes entries