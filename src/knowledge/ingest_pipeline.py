Auto-ingestion pipeline for the agent knowledge base.

Automated post-task knowledge capture: every completed task triggers a hook
that distils the run into a durable, reusable record.  Two entry points:

1. ``post_task_ingest(task_id, trace)`` -- a post-task hook invoked by the
   orchestrator the moment a task completes.  It loads the full execution
   trace and extracts

   * the task type and a normalized *intent signature*,
   * the tools / APIs actually exercised,
   * the winning prompt template (the variant that produced the successful
     completion),
   * the parameter values and retries that mattered (backoff counts,
     corrected arguments, rate-limit workarounds),
   * a 1-2 sentence reusable lesson learned from the run.

   The result is embedded with a local sentence-transformer model and written
   to ``knowledge/entries/*.json`` -- one structured JSON record per file,
   named after the record id -- or, on a signature match, merged into the
   existing record so no duplicate is ever appended.

2. ``python -m src.knowledge.ingest_pipeline --backfill 7`` -- a batch job
   that replays the last 7 days of task logs and ingests them the same way.
   At ~563 tasks/day this seeds roughly 3,900 candidate entries, so the KB is
   non-empty on day one and a missed hook never loses a run.  ``--since 24h``
   remains available for ad-hoc windows.

Auto-ingest job (per completed task)
-----------------------------------

``auto_ingest(task_id)`` is the scheduled job that runs on every completed
task.  It is gated on outcome and score:

    if trace.outcome != "success" or trace.score < 0.9:
        return None                      # only confident successes are kept

For a run that passes the gate it extracts exactly five fields into a KB
entry:

    task_signature      stable hash of (task_type, normalized intent, tool set)
    inputs_normalized   the request with ids/timestamps/paths stripped and
                        whitespace, casing and enum values canonicalized
    winning_strategy    the prompt template / plan variant that produced the
                        successful completion
    tool_sequence       ordered list of tools actually exercised, with the
                        arguments that mattered
    duration            wall-clock seconds for the run

The entry is embedded on ``task_signature`` (not on the free-text lesson) so
that near-identical task shapes land on near-identical vectors, and it carries
provenance alongside the payload:

    source_task_id      the task the record was distilled from
    timestamp           ISO-8601 ingest time
    hit_count           1 on first write, incremented on every later merge

A full record on disk looks like::

    {
      "id": "kb_01H8...",
      "task_signature": "9f2c...",
      "inputs_normalized": {"domain": "...", "goal": "pricing table"},
      "winning_strategy": "sitemap-first, then /pricing fetch",
      "tool_sequence": ["search", "fetch", "fetch"],
      "duration": 41.7,
      "source_task_id": "task_01H7...",
      "timestamp": "2025-01-01T00:00:00+00:00",
      "hit_count": 1,
      "embedding_model": "all-MiniLM-L6-v2"
    }

Nightly dedup pass
------------------

``dedup_pass()`` runs once a night over ``knowledge/entries/`` and
``knowledge/vectors.faiss``.  For each entry it compares its signature
embedding against the index and merges any pair whose cosine similarity is
strictly greater than 0.92:

    if cosine(a.embedding, b.embedding) > 0.92:
        keep = a if a.hit_count >= b.hit_count else b
        keep.hit_count += other.hit_count
        keep.timestamp = max(keep.timestamp, other.timestamp)
        drop(other)                      # file removed, index entry rebuilt

The surviving record keeps the richer provenance (the earliest
``source_task_id`` is retained in ``merged_from``), so merging raises
``hit_count`` instead of duplicating.  The FAISS index is rebuilt in the same
pass so the 0.92 threshold is always evaluated against current vectors.

Seeding
-------

The KB ships empty.  The first run of the job back-fills the last 7 days of
task traces through the same gated path, so the nightly dedup pass has real
candidates to collapse and retrieval is useful before the first live hook
fires.  Because ingestion is idempotent on ``task_signature`` and the dedup
pass collapses anything above 0.92 cosine, the KB converges on one entry per
recurring task shape regardless of how many times a hook or a back-fill
replays it.

Dense vectors for the normalized signature are mirrored into
``knowledge/vectors.faiss`` (an ``IndexFlatIP`` over L2-normalized embeddings,
so cosine similarity is a plain inner product) and retrieval is ANN rather
than a linear scan of the entries directory.
``src/knowledge/retriever.py`` exposes ``retrieve(query, k=3,
threshold=0.72)`` on top of this index; the helper in this module re-exports
it for convenience.