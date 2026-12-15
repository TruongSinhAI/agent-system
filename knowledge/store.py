Persistent knowledge store for completed tasks (SQLite + JSONL export).

The module exposes :class:`KnowledgeStore`, a small memory for the task
executor.  Every task that finishes successfully is written to the store, and
every task that is about to run first consults the store for the most similar
prior tasks.

Storage layout
--------------

``~/.system/kb.sqlite``
    SQLite database holding one row per entry (the authoritative record).
    ``steps`` and ``tools_used`` are stored as JSON arrays; ``embeddings`` is
    stored as a packed little-endian float32 blob.

``~/.system/kb.jsonl``
    Mirror export rewritten after every mutation.  One JSON object per line::

        {
          "id":             str,        # uuid4 hex, unique
          "task_signature": str,        # normalised task fingerprint (dedup key)
          "intent":         str,        # free-text description of the task
          "steps":          [str],      # ordered step descriptions
          "tools_used":     [str],      # tool names, in call order
          "duration_ms":    int,
          "outcome":        str,        # "success" | "failure" | ...
          "created_at":     str,        # ISO-8601 UTC
          "hits":           int,
          "last_hit_at":    str | None, # ISO-8601 UTC
          "embeddings":     [float],    # L2-normalised, length EMBEDDING_DIM
        }

``knowledge/store.json``
    Auto-harvest mirror written by :class:`HarvestStore` after every successful
    task.  Keyed by a hash of the normalised input signature; each record
    carries ``seen_count`` and ``last_used`` so the file can be LRU-evicted.

Public interface
----------------

``add(entry)``
    Persist a new entry and return its id.  ``embeddings`` may be omitted; it
    is then derived from ``intent`` with a deterministic hashing embedder, so
    the store never needs a network or a model download to work.

``search(query, k=5)``
    Cosine similarity over the cached embeddings, highest first.

``record_hit(id)``
    Bump the hit counter and stamp ``last_hit