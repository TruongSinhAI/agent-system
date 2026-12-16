"""Persistent knowledge store.

This module implements a self-updating knowledge base that learns from every
completed task.  It is dependency-free (stdlib only): the durable store is a
SQLite database at ``kb/index.db`` (mirrored to an append-only JSONL log at
``kb/entries.jsonl`` so the index can always be rebuilt from scratch).

Public API
----------
``KnowledgeStore.add(entry)``
    Insert or update one entry.  ``entry`` is a dict with

    ``{id, kind, content, tags, source_task_id, created_at, use_count,
      last_used_at, score}``

    where ``kind`` is one of ``KINDS`` (``fact`` | ``procedure`` |
    ``failure_pattern`` | ``preference``), ``tags`` is a list of strings and
    ``score`` defaults to 1.0.  A repeat write for the same ``(kind, content)``
    pair updates the existing row instead of duplicating it.  Returns the stored
    entry (with ``id`` filled in).

``KnowledgeStore.search(query, k=5, tags=None, kind=None)``
    BM25 full-text search over ``content`` (FTS5 when the bundled sqlite
    supports it, otherwise a pure-python BM25 over the same corpus), blended
    with the stored ``score`` and ``use_count``.  ``tags`` is an AND-filter on
    the tag index; ``kind`` restricts to one kind.  Matched rows have their
    ``use_count``/``last_used_at`` bumped.  Returns up to *k* dicts.

``KnowledgeStore.decay(now=None)``
    Down-weight every entry that has not been used for ``DECAY_AFTER_DAYS``
    (30) days: ``score = max(SCORE_FLOOR, score * DECAY_FACTOR)``.  Entries
    that were never used are measured from ``created_at``.  Returns the number
    of rows decayed.

``KnowledgeStore.get(entry_id)`` / ``KnowledgeStore.rebuild()``
    Exact lookup, and a full reload of the JSONL mirror into the SQLite index.

Entry schema
------------
``id``              row id (autoincrement)
``kind``            ``fact`` | ``procedure`` | ``failure_pattern`` | ``preference``
``content