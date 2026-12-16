Persistent knowledge store for the knowledge base.

Backed by SQLite at `~/.system/knowledge.db`, created on first use.  The store
runs as a post-hook at the end of every successful task.  The hook performs
*write-through capture*: it persists one record per task into the `entries`
table and commits before the hook returns, so a crash after the task never
loses the record.  Unlike the previous JSONL + in-memory-index design, the
store is durable and typed: every row carries a `kind`, a tag list, and a
confidence that decays with age.  The store starts empty (0 entries) and is
backfilled from the last 7 days of captured traces by `KBSeeder`, so rows only
exist once a workflow has actually been observed.

Auto-capture
------------
Every completed task is captured by the post-hook as a single task record and
written through `KnowledgeBase.ingest()`; one task produces exactly one record,
appended in completion order and committed with the same transaction as the
derived KB entry:

    {
        "task_id":     "<uuid4>",
        "timestamp":   "<ISO-8601, task completion>",
        "intent":      "<normalized task prompt / goal statement>",
        "tool_calls":  ["<tool>", ...],          # ordered invocation sequence
        "params":      { "<tool>": { ... } },    # per-call argument map
        "duration_ms": <int>,
        "outcome":     "success"|"failure"|"partial",
        "retry_count": <int>
    }

Raw records land in `task_records` (append-only, never mutated); `ingest()`
then derives an `entries` row from them — `intent` is normalized into `key`, the
serialized record becomes `value`, `kind` is inferred from `outcome` and
`retry_count` (`fix` when retried or failed, `pattern` otherwise), and
`source_task_id` is set to `task_id`.  Capture is fire-and-forget from the
hook's point of view: a failed ingest is logged and never fails the task.

Schema
------
    CREATE TABLE entries (
        id              TEXT PRIMARY KEY,     -- UUID4
        key             TEXT NOT NULL,        -- normalized lookup key / task_signature
        value           TEXT NOT NULL,        -- captured payload
        kind            TEXT NOT NULL CHECK (kind IN ('pattern','fact','fix','preference')),
        tags            TEXT NOT NULL,        -- JSON array of strings
        source_task_id  TEXT,
        confidence      REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
        hit_count       INTEGER NOT NULL DEFAULT 1,
        created_at      TEXT NOT NULL,        -- ISO-8601
        updated_at      TEXT NOT NULL         -- ISO-8601
    );
    CREATE UNIQUE INDEX entries_key ON entries(key);
    CREATE INDEX entries_kind ON entries(kind);
    CREATE INDEX entries_updated_at ON entries(updated_at);

    CREATE TABLE task_records (
        task_id      TEXT PRIMARY KEY,        -- UUID4
        timestamp    TEXT NOT NULL,           -- ISO-8601
        intent       TEXT NOT NULL,
        tool_calls   TEXT NOT NULL,           -- JSON array of strings
        params       TEXT NOT NULL,           -- JSON object
        duration_ms  INTEGER NOT NULL,
        outcome      TEXT NOT NULL CHECK (outcome IN ('success','failure','partial')),
        retry_count  INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX task_records_timestamp ON task_records(timestamp);

`tags` is stored as a JSON array and (de)serialized at the boundary; callers
always see `List[str]`.  `key` is the deduplication identity: it is the SHA-1
of the normalized prompt plus the ordered tool sequence (lower-cased, absolute
paths collapsed, UUID/hash/timestamp/number tokens replaced by placeholders,
punctuation folded, whitespace collapsed).  Because the hash is deterministic,
`put()` upserts on it: a repeated identical workflow does **not** create a
second row, it increments `hit_count` and refreshes `updated_at` and
`confidence` instead.

KnowledgeBase
-------------
`KnowledgeBase` is the public facade over `KnowledgeStore` (same object, exported
under both names).  All methods are `async` and run on a single SQLite
connection guarded by an asyncio lock; writes are committed per call.

    kb = KnowledgeBase(path="~/.system/knowledge.db")   # opens/creates the DB
    await kb.ingest(task_record)            -> Entry          # auto-capture: one row per completed task
    await kb.put(entry)                     -> Entry          # upsert by key, write-through commit
    await kb.get(query, k=5)                -> List[Entry]    # hybrid search, top-k
    await kb.consolidate(threshold=0.85)    -> ConsolidationReport
    await kb.decay(stale_days=30)           -> int            # rows aged out, returns count decayed
    await kb.seed(min_occurrences=3)        -> SeedReport     # manual KBSeeder run
    await kb.stats()                        -> Stats          # entry_count, by_kind, coverage, last_ingest

`ingest(task_record)` accepts the auto-capture dict above, appends it to
`task_records`, derives and upserts the matching `entries` row, and returns the
entry.  `task_id`, `timestamp` and `retry_count` are filled in when omitted;
`outcome` defaults to `success`.  It is idempotent per `task_id`: re-ingesting
the same record updates the existing row instead of duplicating it.

`put()` accepts a dict with any subset of the schema fields; `id`, `created_at`,
`updated_at` and `hit_count` are filled in when omitted, `confidence` is seeded
from the hit count, and `tags` defaults to `[]`.  `get()` is hybrid: a keyword
pass over `key` tokens and `value` terms is fused with a dense-embedding cosine
pass over `value`, weighted 0.4/0.6, filtered by optional `kind`/`tags`, and the
top `k` (default 5) entries are returned.  Results are injected into the planner
prompt as a `## Prior successful