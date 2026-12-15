Automatic post-task capture hook
--------------------------------
:func:`install_auto_capture_hook` registers the unconditional post-task hook
that writes **exactly one

Auto-ingest pipeline
--------------------
:func:`auto_ingest` is the unconditional post-task ingest pass.  After every
completed task it serialises the task spec, the tool-call sequence, the final
output, and the timing/token metadata into a single KB record with the schema
``{id, task_type, prompt_hash, tool_trace, output_summary, duration_ms,
tokens, created_at, embedding}``.  ``prompt_hash`` is the SHA-256 of the
normalised task spec, ``tool_trace`` the ordered list of tool invocations,
``output_summary`` a truncated rendering of the final output, and
``embedding`` the dense vector produced by the configured embedder.

Deduplication is by the composite fingerprint ``prompt_hash`` +
``tool_trace``: a second task with the same fingerprint does not append a new
row but increments ``seen_count`` and refreshes ``last_ingested_at`` on the
existing record, so 933 daily tasks collapse to a bounded set of distinct
recipes instead of 933 near-identical rows.

The pass is triggered from the task executor's ``on_success`` hook
(:func:`install_auto_ingest`), and is non-blocking: records are pushed onto an
in-process queue and flushed in batches of :data:`AUTO_INGEST_BATCH_SIZE` (50)
or on a :data:`AUTO_INGEST_FLUSH_INTERVAL` timer, whichever fires first, so
the completion path never waits on the KB write::

    from src.core.knowledge import install_auto_ingest

    install_auto_ingest(executor)