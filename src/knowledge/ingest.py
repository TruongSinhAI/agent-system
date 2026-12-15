#!/usr/bin/env python3
"""Knowledge-base writer + backfill for the agent runtime.

Seven responsibilities live in this module:

1. **Runtime writer** -- ``KnowledgeBase.ingest(outcome)`` is called from the
   task runner's ``finally`` block after every task.  It serializes a single
   structured entry::

       {
         task_type, input_signature, plan, steps, tool_calls,
         output_hash, rubric_score, latency, cost, tags
       }

   Entries are *deduplicated* by a normalized signature built from
   ``sorted(tool-call sequence) + task_type + input hash``.  Repeated task
   types therefore collapse onto one row that accumulates counters
   (``seen_count``, ``avg_score``, ``avg_latency``, ``total_cost``, ...)
   instead of producing hundreds of near-identical rows.

2. **Post-task knowledge extraction** -- ``KnowledgeIngester.ingest(task_record)``
   is the automatic teardown hook.  After every completed task it writes one
   JSON entry per task to ``knowledge/entries/*.json`` using the canonical
   schema::

       {
         id, task_type, timestamp, intent_summary, inputs_hash,
         steps_taken[], tools_used[], artifacts_written[],
         duration_ms, tokens_used, verification_result, reusable,
         seen_count, confidence
       }

   ``intent_summary`` is an LLM-compressed 1-2 sentence restatement of the
   task (with a deterministic heuristic fallback when no model is wired in).
   Entries are deduplicated on ``(task_type, inputs_hash)``: a repeat of the
   same work increments ``seen_count`` on the existing file instead of
   creating a duplicate, and entries seen more than three times are marked
   ``confidence: "high"``.  ``KnowledgeIngester.ingest_batch()`` runs the same
   logic over historical task logs for backfill.

3. **Backfill** -- ``python scripts/backfill_kb.py --days 30`` (or
   ``python scripts/backfill_knowledge.py --days 30``) seeds the same store
   from existing task logs, and additionally clusters historical traces by
   ``task_class`` to synthesize ~10-20 canonical playbook entries

4. **Automatic JSONL knowledge capture** -- every completed task appends one
   JSONL record to ``knowledge/base.jsonl`` (append-only, one object per line,
   created on first write) using the schema::

       {
         id, ts, task_type, prompt_hash, plan_steps[], tools_used[],
         duration_ms, tokens, retries, outcome, artifacts[],
         extracted_facts[]
       }

   ``extract_facts()`` runs after the task finishes and issues a single cheap
   LLM call that returns 1-3 reusable heuristics phrased as
   ``"when task_type==X, do Y because Z"``.  Each extracted fact is tagged with
   the task's embedding vector so it can be retrieved later by semantic
   similarity rather than by exact ``task_type`` match.  Failures in the
   heuristic extraction are non-fatal: the record is still written with an
   empty ``extracted_facts[]`` and ``outcome`` reflecting the real task result.

   ``python scripts/backfill_knowledge_base.py --days 30`` replays the existing
   task log for the last 30 days through the same writer so the currently-empty
   knowledge base is not empty tomorrow.

5. **Automatic post-task distillation** -- after every *successful* task the
   orchestrator's completion hook makes a single call::

       KB.ingest(task_result)

   The pipeline distills that result into a reusable pattern in three stages:

   a. **Signature extraction** -- ``task_result`` is reduced to a canonical
      signature consisting of the normalized intent (stemmed, lowercased,
      stop-word-stripped restatement), the ordered tool-call sequence, and the
      salient parameters (argument keys/values that actually influenced the
      run).  Volatile fields -- timestamps, ids, temp paths -- are stripped
      before hashing so two runs of the same work collapse together.

   b. **Clustering** -- the signature's embedding is compared against every
      existing entry with cosine similarity.  The nearest entry wins when
      similarity is at or above the **0.85 threshold**; otherwise the signature
      is treated as novel and starts a new cluster.

   c. **Upsert** -- the winning entry (or a fresh one) is written with::

           {
             intent_pattern, winning_tool_sequence, params,
             duration_ms, token_cost, occurrence_count, last_seen,
             confidence
           }

      ``occurrence_count`` and ``last_seen`` are maintained across repeats,
      ``duration_ms``/``token_cost`` track the latest observed cost, and
      ``confidence`` is derived from the occurrence count and the failure rate
      of the cluster.

   Entries live in ``knowledge/entries.jsonl``; every upsert also appends a
   record to an append-only changelog alongside it, so the history of how a
   pattern evolved (and who last touched it) is never lost.

   Writes are gated behind a **quality filter**: a pattern is only promoted to
   ``status: "trusted"`` once it has occurred ``>= 3`` times with **zero
   failures**.  Below that bar the entry stays ``status: "candidate"`` and is
   excluded from trusted lookup, keeping noisy one-off traces from polluting
   the playbook.  Distillation failures are non-fatal -- the task result is
   preserved and the next completion hook retries.

6. **Nightly success-trajectory ingestion** -- ``SuccessTrajectoryIngestor``
   runs on a nightly schedule over the task log and auto-prompts high-value
   successful trajectories into the knowledge base, so proven playbooks are
   harvested in bulk rather than one task at a time.

   a. **Selection** -- only tasks with ``status=success`` are considered;
      failures, cancellations, and timeouts are skipped entirely.  For each
      surviving trajectory the ingestor extracts::

           (task_type, normalized_input_signature, tool_call_sequence,
            final_output_shape, duration_ms, token_cost)

      ``normalized_input_signature`` is the same canonical, volatile-field-
      stripped signature used by post-task distillation, and
      ``final_output_shape`` captures the structural shape of the result
      (types, key names, cardinalities) rather than its literal contents.

   b. **Generalization + write** -- each selected trajectory is generalized
      into a pattern record and written to ``knowledge/patterns/`` keyed by
      ``task_type`` + input signature::

           {
             task_type, input_signature, tool_call_sequence,
             final_output_shape, median_duration_ms, median_token_cost,
             seen_count, last_seen, status
           }

   c. **Deduplication** -- the input signature's embedding is compared against
      existing patterns by cosine similarity.  A similarity above the
      **0.92 threshold** merges into the existing pattern: ``seen_count`` is
      incremented, ``last_seen`` is refreshed, and the median ``duration_ms``
      / ``token_cost`` are recomputed over the accumulated observations so a
      single slow outlier cannot skew the recorded cost.  Signatures below the
      threshold start a new pattern.

   d. **Promotion gate** -- entries with ``seen_count < 3`` are staged in
      ``knowledge/patterns/_candidates.jsonl`` rather than promoted, so only
      recurring, proven trajectories reach the main store.

7. **Success-signature KB writer** -- ``SignatureKBWriter.record(task_result)``
   is the per-task hook that turns *repeatable success* into a durable,
   searchable knowledge-base entry.  It runs after every successful task and
   works entirely from the normalized task signature:

   a. **Signature hashing** -- the writer builds a canonical signature from
      ``task_type`` + the *input schema* (sorted parameter names and types,
      not values) + the ordered **tool call sequence**, then hashes it to a
      stable ``signature`` id::

           signature = sha1(task_type | normalized_input_schema | tool_seq)

      Volatile fields (timestamps, run ids, temp paths, absolute paths) are
      stripped before hashing, so two runs of the same work collapse onto the
      same signature regardless of when or where they happened.

   b. **Occurrence gate