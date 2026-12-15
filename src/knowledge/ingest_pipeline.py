"""Auto-ingestion pipeline for the agent knowledge base.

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

Each record on disk looks like::

    {
      "id": "kb_01H8...",
      "created_at": "2025-01-01T00:00:00+00:00",
      "task_signature": "9f2c...",
      "task_type": "web_research",
      "tools": ["search", "fetch"],
      "winning_prompt_snippet": "Find pricing pages for ... then tabulate",
      "params": {"search": {"query": "..."}, "retries": 2},
      "lesson": "Pricing pages are usually behind /pricing; fetch the sitemap first.",
      "tags": ["web_research", "pricing", "retry"],
      "confidence": 0.86,
      "hit_count": 1
    }

``task_signature`` is a stable hash over (task_type, normalized intent, tool
set).  Ingestion is therefore idempotent: on a hash collision the matching
record's ``hit_count`` is incremented (and ``confidence``/``lesson`` refreshed
if the newer run scored better) instead of writing a second file, so the KB
converges on one entry per recurring task shape.

Dense vectors for the normalized intent are mirrored into
``knowledge/vectors.faiss`` (an ``IndexFlatIP`` over L2-normalized embeddings)
so retrieval is ANN rather than a linear scan of the entries directory.
``src/knowledge/retriever.py`` exposes ``retrieve(query, k=3,
threshold=0.72)`` on top of this index; the helper in this module re-exports
it for convenience.
"""