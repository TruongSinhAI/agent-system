Automatic post-task capture hook
--------------------------------
:func:`install_auto_capture_hook` registers the unconditional post-task hook
that writes **exactly one** structured record per successful task into the
knowledge base.

Post-task capture hook
----------------------
:func:`auto_capture` runs after every successful task and appends a single
structured record to the knowledge base with the schema
``{task_id, timestamp, task_type, prompt_hash, tools_invoked, token_cost,
duration_ms, output_signature, extracted_reusable_pattern}``, where
``prompt_hash`` is the SHA-256 of the normalised task spec, ``tools_invoked``
the ordered list of tool names, ``output_signature`` the embedding of the
final output, and ``extracted_reusable_pattern`` the distilled execution
recipe emitted by the extractor.

Capture is gated by a config flag in ``config/knowledge_policy.yaml``::

    capture: on_success
    sample_rate:
      routine: 0.10
      novel: 1.0

Routine tasks (those whose ``task_signature`` already appears in the corpus)
are sampled at ``sample_rate: 0.10`` so the KB grows with signal instead of
noise, while novel or long-running tasks (duration above
``AUTO_INGEST_FLUSH_INTERVAL``-scaled threshold, or an unseen signature) are
captured at ``sample_rate: 1.0``.  The hook is registered with
:func:`install_auto_capture_hook` and never blocks the completion path.

Entries are stored append-only in ``knowledge/entries.jsonl``.  A nightly
compaction job (:func:`compact_entries`) clusters near-duplicate task
signatures by cosine similarity on the embedding of ``output_signature``,
merging any pair above ``0.85`` into one cluster, and promotes clusters with
``>= 3`` occurrences into first-class ``playbook`` entries carrying the
shared ``extracted_reusable_pattern``::

    from src.core.knowledge import install_auto_capture_hook, compact_entries

    install_auto_capture_hook(executor, policy="config/knowledge_policy.yaml")
    compact_entries("knowledge/entries.jsonl", threshold=0.85, promote_at=3)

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

Knowledge collector
-------------------
:func:`KnowledgeCollector` is the post-task hook that writes one JSON entry per
completed task to ``knowledge/entries/{YYYY-MM-DD}/{task_id}.json``, where the
date directory is the task's local completion date and ``task_id`` is the
executor-assigned identifier.  Each entry has the schema
``{"task_id", "timestamp", "task_type", "prompt_hash", "inputs_summary",
"output_hash", "tool_calls", "duration_ms", "token_in", "token_out",
"retry_count", "success"}``, with ``inputs_summary`` truncated to 500
characters, ``output_hash`` the SHA-256 of the final output, and ``tool_calls``
an ordered list of ``{"name", "args_keys", "duration_ms", "status"}`` objects
(only the argument *keys* are recorded, never the values, so no secrets reach
disk).  ``success`` mirrors the task's terminal status.

Deduplication is by ``prompt_hash``: before writing, the collector checks the
day's index for an entry with the same hash, and on a match increments
``occurrences`` and appends the new run to ``variants[]`` instead of writing a
second file, so repeated identical prompts accumulate evidence in one place
rather than producing one file per run.

:func:`KnowledgeCollector.bootstrap` backfills the collector from the existing
task log so the knowledge base is seeded immediately rather than waiting for
future runs; it walks the log newest-first and stops after ``limit`` (200 by
default) tasks, applying the same deduplication rule, and is idempotent so a
second bootstrap only adds tasks not already present::

    from src.core.knowledge import KnowledgeCollector

    collector = KnowledgeCollector("knowledge/entries")
    collector.bootstrap(limit=200)
    collector.install(executor)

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