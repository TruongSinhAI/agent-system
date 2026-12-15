```python
"""Persistent store of reusable task patterns (SQLite + vector index).

The module exposes :class:`KnowledgeStore`, a small knowledge base that keeps
learned execution patterns -- procedures, facts, pitfalls and tool usages --
in a single SQLite database plus a nearest-neighbour vector index.

Storage layout
--------------

``knowledge/knowledge.db``
    SQLite database holding one row per entry (the authoritative record) and,
    when neither ``sqlite-vec`` nor ``FAISS`` is importable, a BLOB column
    used by the pure-python linear-scan fallback index.

``knowledge/index.faiss``
    Optional FAISS ``IndexFlatIP`` mirror, used only when FAISS is available.

Vector backend selection is automatic: ``sqlite-vec`` > ``FAISS`` > pure
python.  All three expose the same tiny interface (``upsert`` / ``delete`` /
``search`` / ``count``), so the store behaves identically whichever one is
active; :attr:`KnowledgeStore.backend` reports what was chosen.

Entry schema::

    {
      "id":             str,   # uuid4 hex, unique
      "kind":           str,   # "procedure" | "fact" | "pitfall" | "tool_usage"
      "task_type":      str,   # coarse task bucket, e.g. "file_edit"
      "text":           str,   # the reusable knowledge, embedded verbatim
      "source_task_id": str,   # task that produced this entry ("" if unknown)
      "embedding":      [float],  # L2-normalised, length EMBEDDING_DIM
      "created_at":     str,   # ISO-8601 UTC
      "last_used_at":   str,   # ISO-8601 UTC
      "use_count":      int,
      "success_count":  int,
      "fail_count":     int,
      "confidence":     float, # Beta(1,1) posterior mean in (0, 1)
    }

``embedding`` is optional on input: when omitted it is derived from ``text``
with a deterministic hashing embedder, so the store never needs a network or a
model download to work.  Supply your own vector to override that