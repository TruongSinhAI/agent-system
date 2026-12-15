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

Auto-extraction pipeline
------------------------
:func:`auto_extract` is the end-of-day distillation pass that runs against the
raw records accumulated by :func:`auto_ingest` and writes distilled entries
into the (currently empty) knowledge base.  For each completed task it captures
the tuple ``(task_type, tool/agent sequence, input schema shape, duration,
output validation result)`` and emits a knowledge entry with the schema
``{key, pattern, params, hit_count, last_used, confidence}``, where ``key`` is
the normalised task signature, ``pattern`` the winning execution sequence,
``params`` the observed ``{retries, timeouts, model, tool_versions}``,
``hit_count`` the number of tasks that produced this signature, ``last_used``
the timestamp of the most recent occurrence, and ``confidence`` derived from
the output validation result and the consistency of the observed pattern.

Deduplication is by ``task_signature``: a repeated identical task does not
create a new row but increments ``hit_count`` and refreshes ``last_used`` on
the existing entry, so the corpus stays bounded by the number of distinct task
shapes rather than the number of daily runs.

The pass is scheduled at end-of-day (:func:`install_auto_extract`) and seeds
itself from today's 1011 traces as the initial corpus::

    from src.core.knowledge import install_auto_extract

    install_auto_extract(kb, scheduler)