```python
"""
case_store.py — Persistent episodic memory for agent tasks.

A CaseStore records completed tasks ("cases") as structured signatures so that
structurally identical or near-identical future tasks can be retrieved as prior
experience (plans, tool sequences, outcomes, near-miss scores, timings).

Storage layout
--------------
1. SQLite (single file, default ``cases.db``) holds the canonical row data:

       case_id              TEXT PRIMARY KEY
       task_signature       TEXT     -- NORMALIZED canonical signature text
       task_type            TEXT     -- coarse task family ("file_edit", "http_fetch", ...)
       intent_norm          TEXT     -- normalized intent only (identifiers stripped)
       task_signature_emb   BLOB     -- float32 little-endian vector (fallback index)
       input_hash           TEXT
       plan                 TEXT     -- JSON
       tool_call_sequence   TEXT     -- JSON
       output_hash          TEXT
       outcome              TEXT     -- 'success' | 'near_miss' | 'failure'
       near_miss_score      REAL
       duration_ms          REAL
       created_at           TEXT     -- ISO-8601 UTC
       schema_version       INTEGER

2. A vector sidecar index accelerates similarity search. Backends, in order of
   preference:

       * ``sqlite-vec``  -> ``vec0`` virtual table with cosine distance
       * ``faiss``       -> IndexFlatIP sidecar file (``<db>.faiss``)
       * ``numpy``       -> brute-force scan of ``task_signature_emb`` (always on)

   The SQLite blob column is the source of truth; the sidecar is a cache and is
   rebuilt automatically when it is missing or out of sync.

Signature normalization
-----------------------
``task_signature`` is *not* the raw user request. Identifiers, absolute paths,
URLs, timestamps, hashes, numbers, quoted literals and long opaque tokens are
replaced with typed placeholders before embedding, so that

    "Read /home/alice/report-2024-03-01.csv and summarize rows for acct 8837192"
    "Read /srv/data/orders-2025-11-09.csv and summarize rows for acct 4410288"

collapse