Persistent knowledge store for the knowledge base.

Backed by SQLite at `~/.system/knowledge.db`, created on first use.  The store
runs as a post-hook at the end of every successful task.  The hook performs
*write-through capture*: it persists one record per task into the `entries`
table and commits before the hook returns, so a crash after the task never
loses the record.  Unlike the previous JSONL + in-memory-index design, the
store is durable and typed: every row carries a `kind`, a tag list, and a
confidence that decays with age.  The store starts empty (0 entries) and is
backfilled by replaying the last 7 days of execution logs through the same
`capture_success()` hook, seeding ~3,600 entries, so rows only exist once a
workflow has actually been observed.

Auto-capture
------------
Every completed task is captured by the post-hook as a single task record and
written through `KnowledgeBase.ingest()`; one task produces exactly one record,
appended in completion order and committed with the same transaction as the
derived KB entry:

    {
        "task_id":         "<uuid4>",
        "timestamp":       "<ISO-8601, task completion>",
        "intent":          "<normalized task prompt / goal statement>",
        "task_signature":  "<sha1 of normalized intent + ordered tool sequence>",
        "task_type":       "<category, e.g. edit|search|build|test>",
        "tool_calls":      ["<tool>", ...],          # ordered invocation sequence
        "params":          { "<tool>": { ... } },    # per-call argument map
        "duration_ms":     <int>,
        "token_count":     <int>,
        "output_hash":     "<sha1 of the task output>",
        "outcome":         "success"|"failure"|"partial",
        "retry_count":     <int>
    }

`capture_success()`
-------------------
`capture_success()` is the post-hook that runs after **every** task completion,
not only after failures.  It builds the record above from the finished task
(`task_signature` is the SHA-1 of the normalized intent concatenated with the
ordered tool sequence, `output_hash` is the SHA-1 of the task output), calls
`KnowledgeBase.ingest()`, and awaits the commit before returning.  This closes
the capture gap that left the KB at 0 entries despite 521 successful tasks in a
single day: those tasks completed without ever reaching the hook, because only
the failure path was wired up.  Backfill replays the last 7 days of execution
logs through the same `capture_success()` hook, so replayed rows are
indistinguishable from live ones and are deduplicated by `task_signature`.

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
        task_id        TEXT PRIMARY KEY,      -- UUID4
        timestamp      TEXT NOT NULL,         -- ISO-8601
        intent         TEXT NOT NULL,
        task_signature TEXT NOT NULL,         -- sha1(intent + tool sequence)
        task_type      TEXT NOT NULL,
        tool_calls     TEXT NOT NULL,         -- JSON array of strings
        params         TEXT NOT NULL,         -- JSON object
        duration_ms    INTEGER NOT NULL,
        token_count    INTEGER NOT NULL,
        output_hash    TEXT NOT NULL,         -- sha1 of task output
        outcome        TEXT NOT NULL CHECK (outcome IN ('success','failure','partial')),
        retry_count    INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX task_records_timestamp ON task_records(timestamp);
    CREATE INDEX task_records_signature ON task_records(task_signature);

`tags` is stored as a JSON array and (de)serialized at the boundary; callers
always see `List[str]`.  `key` is the deduplication identity: it is the SHA-1
of the normalized prompt plus the ordered tool sequence (lower-cased, absolute
paths collapsed, UUID/hash/timestamp/number tokens replaced by placeholders,
punctuation folded, whitespace collapsed) — i.e. `task_signature`.  Because the
hash is deterministic, `put()` upserts on it: a repeated identical workflow does
**not** create a second row, it increments `hit_count` and refreshes
`updated_at` and `confidence` instead.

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
    await kb.backfill(days=7)               -> BackfillReport # replays execution logs via capture_success()
    await kb.stats()                        -> Stats          # entry_count, by_kind, coverage, last_ingest

`ingest(task_record)` accepts the auto-c