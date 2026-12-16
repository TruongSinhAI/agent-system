Persistent knowledge store for completed tasks (SQLite + JSONL export).

The module exposes :class:`KnowledgeStore`, a small memory for the task
executor.  Every task that finishes successfully is written to the store, and
every task that is about to run first consults the store for the most similar
prior tasks.

Storage layout
--------------

``.system/kb.db``
    SQLite database holding one row per entry (the authoritative record).
    ``embedding`` is stored as a packed little-endian float32 blob.

``knowledge/entries.jsonl``
    Mirror export rewritten after every mutation.  One JSON object per line::

        {
          "id":              str,        # uuid4 hex, unique
          "created_at":      str,        # ISO-8601 UTC
          "source_task_id":  str,        # task run that produced this entry
          "kind":            str,        # "fact" | "procedure" | "gotcha" | "preference"
          "key":             str,        # normalised lookup key (dedup key)
          "value":           str,        # payload: text, or JSON for procedures
          "embedding":       [float],    # L2-normalised, length EMBEDDING_DIM
          "hit_count":       int,
          "last_used_at":    str | None, # ISO-8601 UTC
          "confidence":      float,      # 0.0 - 1.0
        }

``knowledge/store.json``
    Auto-harvest mirror written by :class:`HarvestStore` after every successful
    task.  Keyed by a hash of the normalised input signature; each record
    carries ``seen_count`` and ``last_used`` so the file can be LRU-evicted.

Auto-capture hook
-----------------

The task-completion path ends with a capture hook.  After every task succeeds,
the executor serialises a ``KnowledgeEntry`` and appends it to
``knowledge/entries.jsonl`` without any manual curation::

    {
      "task_type":              str,   # e.g. "browser", "shell", "code_edit"
      "normalized_prompt_hash": str,   # sha256 of the lowercased, whitespace-
                                       # collapsed prompt
      "tool_call_sequence":     [str], # ordered tool names actually invoked
      "args_schema":            dict,  # JSON-Schema of the winning arguments
      "duration_ms":            int,
      "tokens_used":            int,
      "retry_count":            int,
      "timestamp":              str,   # ISO-8601 UTC
      "embedding":              [float]
    }

Writes go through an in-memory index that is flushed to disk every 50 writes
(and on shutdown), so the append path stays cheap while the JSONL mirror and
the SQLite table remain consistent.

Public interface
----------------

``add(entry)``
    Append a captured ``KnowledgeEntry`` to the store.  Returns the entry id.
    ``embedding`` may be omitted; it is then derived from the normalised prompt
    hash, the tool sequence and the args schema with a deterministic hashing
    embedder, so the store never needs a network or a model download to work.
    Repeated captures of the same ``(task_type, normalized_prompt_hash)``
    update the existing row instead of duplicating it.

``upsert(entry)``
    Insert or update an entry keyed by ``(kind, key)`` and return its id.
    ``embedding`` may be omitted; it is then derived from ``key`` and ``value``
    with a deterministic hashing embedder, so the store never needs a network
    or a model download to work.  On update, ``confidence`` is raised toward
    1.0 and ``created_at`` is preserved.

``query(text, k=5)``
    Cosine similarity over the cached embeddings, highest first, with
    recency (``last_used_at``) and ``hit_count`` used as tiebreakers.

``stats()``
    Return a dict with ``entries``, ``by_task_type``, ``by_kind``,
    ``pending_flush`` (writes buffered in the in-memory index),
    ``avg_duration_ms``, ``avg_tokens_used`` and ``avg_retry_count``, so the
    accumulated history can be inspected without reading the JSONL file.

``decay()``
    Downgrade ``confidence`` by 0.05 for every entry with ``hit_count == 0``
    whose ``last_used_at`` (or ``created_at``) is older than 30 days.  Entries
    that fall to 0.0 are evicted.  Returns the number of entries touched.

Bootstrap seeding
-----------------

On first open, the store runs a bootstrap job that ingests the last 30 days of
successful task traces and extracts two families of pairs:

* ``("procedure", task_type)`` -> winning tool sequence,
* ``("fact", task_type)`` -> validated parameters.

This means the currently-empty KB starts at ~50+ entries instead of 0, and the
auto-capture hook keeps it growing from day one without manual curation.