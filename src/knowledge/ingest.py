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

14. **``capture_success_trace(task)`` hook** -- a second hook on the same
    task-completion path fires on **every completed task** and appends a
    structured record to ``knowledge/base.jsonl``::

        {
          task_id, task_type, prompt_hash, tool_calls[], params,
          duration_ms, tokens, output_signature, verified: bool
        }

    ``tool_calls[]`` is the ordered list of invoked tool names, ``params`` the
    merged argument object, ``prompt_hash`` a stable digest of the prompt, and
    ``output_signature`` a digest of the final artifact; ``verified`` is set from
    the task's own verification result.

    **Deduplication** is keyed on ``task_type`` + the tool-call signature, so
    repeated identical workflows collapse into a single entry that carries a
    ``count`` and a ``last_seen`` timestamp instead of growing a new line::

        {
          task_type, tool_call_signature, count, last_seen,
          task_id, prompt_hash, tool_calls[], params,
          duration_ms, tokens, output_signature, verified
        }

    On each capture the hook looks up the key: a hit increments ``count`` and
    refreshes ``last_seen`` (rewriting the line in place), a miss appends a new
    entry with ``count: 1``.

    The file is **capped at 50,000 entries**; when an append would exceed the cap,
    entries are evicted LRU-style by ``count`` -- lowest ``count`` first, ties
    broken by oldest ``last_seen`` -- until the file is back under the limit.

15. **``SuccessTraceIngestor``** -- a third hook on the same task-completion path
    runs **after every completed task** and writes a structured record to the
    knowledge base::

        {
          task_signature, tools_invoked, prompt_variant,
          duration_ms, token_cost, retry_count, output_hash
        }

    ``task_signature`` is the normalized task text (lowercased, whitespace- and
    punctuation-stripped) combined with the task type, so semantically identical
    work collapses onto one key regardless of phrasing; ``tools_invoked`` is the
    ordered tool list, ``prompt_variant`` identifies the prompt template/branch
    used, and ``retry_count`` records how many times the task was retried before
    success.

    Today the KB has **0 entries despite 497 successful tasks**, so 100% of the
    system's experience is being discarded; this ingestor closes that gap by
    persisting every trace from the first completed task onward.

    Records are **deduped by ``task_signature``**: a repeat of an existing
    signature updates the stored entry (merging ``tools_invoked``, refreshing
    ``duration_ms``/``token_cost``/``retry_count`` aggregates and ``last_seen``)
    rather than appending a new line, and a new signature is appended.

    The KB is **capped at the 50 highest-reuse signatures per week** -- reuse
    being the deduped occurrence count within the rolling 7-day window; when a
    51st distinct signature appears, the least-reused entry is evicted (ties
    broken by oldest ``last_seen``) so the weekly working set stays bounded.

16. **Auto-capture pipeline at task close** -- invoked as::

        python -m src.knowledge.ingest --from-task <task_id>

    The command runs five stages in order:

    1. **Extract** candidate facts from the closed task's transcript and
       artifacts using **regex + template rules** targeting high-signal
       patterns: error strings (``Traceback``, ``E[0-9]+``, ``FAILED``), config
       values (``key = value``, env vars, flags), timings (durations, timeouts,
       latency figures), and ``we decided X`` / ``decision:`` markers.
    2. **Normalize** each candidate's key to a **slug** (lowercased,
       punctuation-stripped, whitespace-collapsed, length-bounded) so equivalent
       facts collide on one key.
    3. **Upsert on key**: a repeat of an existing key **bumps confidence**, while
       entries not seen within the staleness window take a **confidence decay**,
       so unrefreshed facts fade instead of persisting at full strength.
    4. **Write atomically** to ``knowledge/base.jsonl`` via **temp-file +
       rename**, so a crash mid-write can never leave a truncated or half-written
       knowledge base.
    5. **Emit an ingest report**::

        {
          added, updated, skipped, dupes
        }

    Two flags gate the run: ``--dry-run`` executes extraction, normalization and
    upsert planning but performs no write and leaves ``base.jsonl`` untouched,
    and ``--min-confidence 0.6`` drops any candidate whose confidence falls
    below the threshold (counted as ``skipped`` in the report).

17. **Automatic post-task distiller** -- a fourth hook on the task-completion
    path that runs **after every successful task completion** and extracts::

        {
          task_signature, inputs_hash, tool_sequence,
          final_output_summary, duration_ms, token_cost
        }

    and **upserts** the result into the knowledge base as an entry::

        {
          id, signature, category, steps[], outcome,
          confidence, created_at, hit_count
        }

    ``task_signature`` is the normalized task text, ``inputs_hash`` a digest of
    the merged input arguments, ``tool_sequence`` the ordered tool names, and
    ``final_output_summary`` a truncated digest of the artifact; ``category`` is
    inferred from the task type, ``steps[]`` from the executed plan, ``outcome``
    from the verification result, ``confidence`` from the success margin, and
    ``hit_count`` tracks how often the pattern has recurred.

    Deduplication is keyed on the **signature hash**, so **569 tasks/day collapse
    into a small set of canonical patterns** instead of 569 near-identical rows:
    a repeat of an existing signature hash bumps ``hit_count`` (and refreshes
    ``confidence``) rather than appending a new entry.

    The distiller is wired into the task executor's **``on_success`` hook**, and
    the **last 7 days of run logs are backfilled** through the same path so the
    KB starts non-empty rather than accumulating only from the next completion.