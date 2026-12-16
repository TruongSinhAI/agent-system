"""Persistent knowledge base backend with auto-capture and draft promotion.

Every completed task -- successes included, not just failures -- writes one row
to the knowledge base at ``~/.system/kb.sqlite``.  Rows are keyed on a stable
``key`` so a repeat of the same kind of task upserts in place instead of
appending a duplicate.  The ``value`` and ``tags`` columns are mirrored into an
FTS5 virtual table so long traces can be searched lexically as well as by key.

Dependency-free (stdlib only, ``sqlite3`` ships with CPython).  Ranking is a
confidence- and recency-weighted term overlap: each candidate contributes
``(overlap + tag_overlap) * (0.5 + confidence) * exp(-age_days /
RECENCY_HALF_LIFE_DAYS)`` and the store returns the top *k* by that score, so
recent, frequently-hit, high-confidence entries float to the top and stale ones
decay away without ever being deleted.

Auto-seeding
------------
The knowledge base starts empty, which makes it useless on day one.  To avoid
that, every successful task appends a trace record (task type, tool sequence,
args, duration, output hash) to ``knowledge/candidates.jsonl``.  Those drafts
accumulate from the first run and are folded into the live store by
``promote()`` / ``seed_from_candidates()``, so the store is never at 0 entries
for long.

Auto-capture pipeline
---------------------
On top of the draft/trace path, a post-completion hook writes a structured
``KnowledgeEntry`` for *every* completed task, successful or not:

``{id, task_type, input_signature, strategy_used, outcome, duration_ms,
  tokens, created_at, hit_count}``

``input_signature`` is a sha256 of the normalized prompt/params, and is also
embedded into a fixed-width deterministic vector (:func:`embed`) so entries can
be compared by cosine similarity rather than by exact key.  The pipeline is
wired into the task executor's post-completion hook with
:func:`install_auto_capture`, which is what takes the store from 0 entries to
roughly 556 candidate entries per day with no manual curation.

Entry schema
------------
``id``              int    row id (rowid alias)
``key``             str    stable unique key (normalized)
``value``           str    stored payload / trace text
``tags``            str    comma-joined tag list
``source_task_id``  str    id of the task that produced the entry
``created_at``      float  unix timestamp of first capture
``hit_count``       int    times this key has been read
``last_used_at``    float  unix timestamp of the most recent read
``confidence``      float  0.0-1.0 trust score, blended on rewrite
``canonical``       int    0/1, set once an entry is reused 5 times
``embedding``       str    JSON list of floats, the input_signature vector

Auto-capture entry schema
-------------------------
``id``               str    entry id (uuid4 hex)
``task_type``        str    executor task type
``input_signature``  str    sha256 of normalized prompt/params
``strategy_used``    str    strategy / tool sequence label
``outcome``          str    ``success`` or ``failure``
``duration_ms``      int    wall-clock duration
``tokens``           int    tokens consumed
``created_at``       float  unix timestamp of capture
``hit_count``        int    successful reuses, incremented by ``promote()``

Draft schema (``knowledge/candidates.jsonl``, one JSON object per line)
-----------------------------------------------------------------------
``id`` str, ``task_type`` str, ``tool_sequence`` list, ``args`` dict,
``duration_ms`` int, ``output_hash`` str, ``created_at`` float,
``promoted`` bool.

Public API
----------
``store.add(key, value, tags=(), source_task_id=None, confidence=0.5)``
    Upsert one entry keyed on ``key``.  A repeat match replaces ``value``,
    merges ``tags`` and blends ``confidence`` instead of inserting.  Returns
    the stored entry as a dict.

``store.get(key)``
    Exact-key lookup; bumps ``hit_count`` and ``last_used_at``.  Returns a dict
    or ``None``.

``store.search(query, tags=None, k=5)``
    Return the top *k* entries ranked by confidence/recency-weighted term and
    tag overlap.  Each dict carries an extra ``score`` key.

``store.upsert(entry)``
    Insert or update an auto-captured ``KnowledgeEntry``.  Matching is on
    ``input_signature``; a repeat collapses into the existing row and blends
    ``hit_count`` / ``confidence``.  Returns the stored entry dict.

``store.query(task_type, k=3)``
    Nearest-neighbour lookup over the ``input_signature`` embeddings, filtered
    to ``task_type``, ranked by cosine similarity.  Each dict carries a
    ``similarity`` key.

``store.promote(entry)``
    Increment ``hit_count`` for a successful reuse and flip ``canonical`` to 1
    once the entry has been reused ``CANONICAL_REUSE_THRESHOLD`` (5) times.
    Returns the stored entry dict.

``store.capture(task_type, prompt, params, strategy_used, outcome,
                duration_ms, tokens, task_id=None)``
    Build an entry from raw task inputs and run it through ``upsert()``.  This
    is the body of the post-completion hook.

``install_auto_capture(executor, store=None)``
    Register ``store.capture`` as the executor's post-completion hook so the KB
    grows without manual curation.  Returns the store.

``store.record_trace(task_type, tool_sequence, args, duration_ms,
                     output_hash, task_id=None)``
    Append a draft trace to ``knowledge/candidates.jsonl``.  Called after every
    successful task.  Returns