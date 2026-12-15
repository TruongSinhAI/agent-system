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

Post-task reflection hook
-------------------------
On top of the completion-time capture above, a reflection hook runs after
every successful task and appends a structured record to
``knowledge/entries.jsonl``.  The record schema is::

    {
        "task_id":            "<uuid of the completed task>",
        "timestamp":          "<ISO-8601 completion time>",
        "task_type":          "<executor category>",
        "prompt_summary":     "<abridged, normalised prompt text>",
        "tool_calls_used":    ["<tool name>", ...],
        "duration_ms":        <int>,
        "tokens_used":        <int>,
        "outcome_pattern":    "<success / partial / retry-then-success label>",
        "reusable_insight":   "<one-line generalised lesson>"
    }

Deduplication is by embedding similarity rather than by exact hash.  Each new
record's ``prompt_summary`` is embedded and compared against the embeddings of
the existing entries; when the cosine similarity to any entry is at or above
the threshold of ``0.92`` the record is treated as a repeat of that canonical
pattern and is merged into it (occurrence count, timestamp, and cost fields
updated) instead of being appended.  Below the threshold the record is
appended as a new canonical pattern.  The effect is that a volume of roughly
1191 daily tasks collapses into a small set of canonical patterns, so the
corpus stays queryable and the insight set does not degenerate into near
duplicates.

The hook is wired into the task lifecycle as a non-blocking background worker:
the runner enqueues the finished :class:`TaskResult` onto a bounded queue and
returns immediately, while a single consumer thread performs the embedding,
the similarity comparison, and the append.  Because the main path only performs
the queue push, the hook never adds latency to task execution, and a full or
failing queue drops the reflection rather than stalling the task.