"""Auto-ingestion pipeline for the agent knowledge base.

Two entry points:

1. ``post_task_ingest(task_id, trace)`` -- a post-task hook invoked by the
   orchestrator the moment a task completes.  It loads the full execution
   trace, distils a reusable *recipe* record, embeds the normalized intent
   with a local sentence-transformer model, and either appends a brand new
   KB entry or bumps ``reuse_count`` on the closest existing match.

2. ``python -m src.knowledge.ingest_pipeline --since 24h`` -- a nightly batch
   job that scans every trace produced in the given window and ingests them
   in the same way, so a missed hook never loses a run.  ``--backfill 30``
   replays the last 30 days of task logs to seed an empty KB.

Every ingested task produces one JSONL record in ``knowledge/entries.jsonl``::

    {
      "id": "kb_01H8...",
      "signature_hash": "9f2c...",
      "task_type": "web_research",
      "normalized_intent": "collect sources pricing migration",
      "steps": ["plan", "tool:search", "summarize"],
      "tools": ["search", "fetch"],
      "params": {"search": {"query": "..."}},
      "latency_ms": 12400.0,
      "tokens": 3120,
      "created_at": "2025-01-01T00:00:00+00:00",
      "embedding": [0.012, -0.44, ...],
      "outcome_class": "success",
      "reuse_count": 1
    }

Dense vectors are mirrored into ``knowledge/vectors.faiss`` (an ``IndexFlatIP``
over L2-normalized embeddings) so retrieval is ANN rather than a linear scan
of the JSONL file.  ``src/knowledge/retriever.py`` exposes
``retrieve(query, k=3, threshold=0.72)`` on top of this index; the helper in
this module re-exports it for convenience.

