"""Automatic knowledge-capture pipeline.

This module implements a self-updating knowledge base that learns from every
completed task.  It is intentionally dependency-free (stdlib only): embeddings
fall back to a hashed bag-of-words vector when no external embedder is supplied,
and the journal is a plain append-only JSONL file.

Components
----------
``AutoWriteHook``
    Post-processor appended to the task lifecycle.  After every completed task
    it appends exactly one structured record to the knowledge base::

        {
          "task_signature": "<normalized intent hash>",
          "tool_sequence":  ["read", "edit", "pytest", ...],
          "params":         {...},
          "duration_ms":    1234,
          "token_cost":     5678,
          "retry_count":    1,
          "outcome":        "success" | "failure" | "partial" | "unknown",
          "timestamp":      1712345678.901234
        }

    The hook never raises into the lifecycle: serialization/extraction errors are
    swallowed (and counted) so a broken capture can never fail a task.

``TaskKnowledgeStore``
    JSONL backend rooted at ``data/kb/tasks.jsonl`` (one JSON object per line,
    append-only) with a ``task_signature`` index.  The index is kept in SQLite
    (``data/kb/tasks.sqlite3``, table ``tasks`` + ``idx_tasks_signature``) when
    ``sqlite3``/filesystem permissions allow, otherwise it degrades to an
    in-memory dict rebuilt by scanning the JSONL log.  Use ``by_signature()``
    for O(1) lookup of every historical run of one intent, ``stats()`` for the
    daily outcome roll-up, and ``reindex()`` to rebuild from disk.

``install_auto_write(runner, ...)``
    Wires the hook into a task runner's post-processor chain so that *all*
    outcomes (successes included, not just failures) are persisted rather than
    discarded.

``KnowledgeStore`` / ``AutoIngest`` / ``dedup``
    Semantic layer: cosine similarity over hashed bag-of-words embeddings,
    nearest