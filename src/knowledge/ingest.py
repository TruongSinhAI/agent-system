13. **Automatic post-task ingestion pipeline** -- after every task completes,
    the runner serializes a normalized record::

        {
          task_type, prompt_summary, tools_used, steps,
          duration_ms, token_cost, output_hash
        }

    and appends it to a rolling JSONL buffer at ``data/knowledge/pending.jsonl``
    (file created on first write; the buffer is the only durable state between
    runs).

    A **nightly compaction job** then consumes that buffer: records are clustered
    by ``task_type``, and any cluster that has accumulated **>= 5 occurrences** is
    promoted into a knowledge base entry::

        {
          id, pattern, trigger_conditions, winning_strategy,
          avg_duration_ms, avg_tokens, occurrences, last_seen
        }

    ``pattern`` is derived from the dominant ``tools_used``/``steps`` shape in the
    cluster, ``trigger_conditions`` from the shared ``prompt_summary`` features,
    and ``winning_strategy`` from the highest-scoring ``output_hash`` variant;
    ``avg_duration_ms``/``avg_tokens`` are cluster means and ``occurrences``/
    ``last_seen`` track the cluster size and most recent promotion.

    The job is wired into the existing **task-completion hook**, so the currently
    empty knowledge base (0 entries) begins accumulating from today's 391 tasks
    with no manual curation.