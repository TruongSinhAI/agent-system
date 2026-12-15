"""Automatic knowledge-capture pipeline.

This module implements a self-updating knowledge base that learns from every
completed task.  It is intentionally dependency-free (stdlib only): embeddings
fall back to a hashed bag-of-words vector when no external embedder is supplied,
and the journal is a plain append-only JSONL file.

Post-task extraction
--------------------
After *every* completed task -- successes included -- a lightweight summarizer
runs and writes exactly one structured record::

    {
      "task_signature":    "<normalized intent hash>",
      "plan_used":         "read_then_edit",
      "tool_calls":        ["read", "edit", "pytest"],
      "duration_ms":       1234,
      "outcome":           "success" | "failure" | "partial" | "unknown",
      "reusable_insight":  "edit+pytest succeeded for 'normalize config keys'",
      # bookkeeping
      "use_count":         1,
      "first_seen_at":     1712345678.901234,
      "last_used_at":      1712345678.901234,
      "timestamp":         1712345678.901234
    }

Deduplication
-------------
Records are embedded and compared against existing entries.  Anything at or
above ``DEDUP_THRESHOLD`` (0.92) cosine similarity is treated as the *same*
pattern: the store increments ``use_count`` and refreshes ``last_used_at``
instead of appending a duplicate.  Sub-threshold records are appended as new
entries.

Components
----------
``KnowledgeStore``
    Semantic layer rooted at ``data/kb/knowledge.jsonl`` (append-only JSONL)
    with an embedding index.  ``KnowledgeStore.record(task_result)`` is the
    single write entry point: it summarizes, dedups, and persists.  The index is
    mirrored into SQLite (``data/kb/knowledge.sqlite3``, table ``knowledge`` +
    ``idx_knowledge_signature``) when ``sqlite3``/filesystem permissions allow,
    otherwise it degrades to an in-memory dict rebuilt by scanning the JSONL
    log.  Use ``by_signature()``, ``similar()``, ``stats