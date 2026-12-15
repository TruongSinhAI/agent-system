Automatic task-completion capture
---------------------------------
:func:`capture_task_result` is the completion-time capture pass.  On every
successful task it extracts the tuple ``(task_signature, input_shape,
tool_sequence, prompt_template_used, duration_ms, token_cost)`` from the
:class:`TaskResult` and upserts one record into
``knowledge_base/entries.jsonl`` keyed by ``signature_hash``, the SHA-256 of
the normalised ``task_signature``.  Each record carries the schema
``{signature_hash, task_signature, input_shape, tool_sequence,
prompt_template_used, duration_ms, token_cost, occurrences, confidence,
first_seen, last_seen}``.

The upsert is the dedupe rule: a task whose ``signature_hash`` is already
present does **not** append a new row.  Instead the existing record is merged
in place — ``occurrences`` is incremented, ``confidence`` is incremented by
one step on the capped ladder (``min(0.99, confidence + 0.05)``), ``last_seen``
is refreshed to the new completion timestamp, and ``duration_ms`` /
``token_cost`` are folded into a running mean so the stored cost reflects the
whole population rather than the latest run.  Only a genuinely new signature
hash appends, so the corpus grows with distinct task shapes and not with task
volume.

Capture is exposed as :meth:`KnowledgeCollector.record` and is called from the
task runner's ``finally`` block, so the capture path is entered on every exit
and never blocks the success or failure path::

    from src.core.knowledge import KnowledgeCollector

    collector = KnowledgeCollector("knowledge_base/entries.jsonl")

    def run(result: TaskResult):
        try:
            return executor.execute(result)
        finally:
            collector.record(result)

:meth:`KnowledgeCollector.record` is a no-op for failed tasks and for results
carrying no ``task_signature``; it appends the serialised record to an
in-process buffer and flushes on a batch boundary, so the ``finally`` block
performs no synchronous KB write.