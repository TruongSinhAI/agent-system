13. **Post-task pattern-ingestion pipeline** -- after every *successful* task
    the runner normalizes the trace (intent, tools called, argument shapes,

14. **Automatic trace-to-knowledge ingestion pipeline** -- after every task
    completes, the runner serializes a normalized record::

        {
          task_id, task_type, prompt_hash, tool_calls[], args,
          duration_ms, tokens, result_summary, success
        }

    and appends it to ``.traces/YYYY-MM-DD.jsonl`` (one object per line, file
    created on first write for that day).

    ``KnowledgeIngestor.ingest(trace)`` consumes those records and computes a
    similarity key from ``task_type`` plus a **normalized prompt embedding**.
    When a near-duplicate already exists in the store -- cosine similarity
    **>= 0.85** -- the matching entry's ``seen_count`` is incremented and the
    new ``args`` are appended to its ``variants`` list; otherwise a brand-new
    entry is created in ``knowledge/entries.jsonl``::

        {
          id, key, task_type, canonical_prompt, winning_args,
          seen_count, last_used, avg_duration_ms, avg_tokens, success_rate
        }

    The pipeline is registered as a **post-task hook**, so the currently-empty
    knowledge base grows on every run without manual curation.