Persistent knowledge store for the knowledge base.

Backed by SQLite at `~/.system/knowledge.db`, created on first use.  The store
runs as a post-hook at the end of every successful task.  The hook performs
*write-through capture*: it persists one record per task into the `entries`
table and commits before the hook returns, so a crash after the task never
loses the record.  Unlike the previous JSONL + in-memory-index design, the
store is durable and typed: every row carries a `kind`, a tag list, and a
confidence that decays with age.  The store is seeded with 3 bootstrap entries
derived from today's 331 tasks, so it is never empty on first retrieval.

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

`tags` is stored as a JSON array and (de)serialized at the boundary; callers
always see `List[str]`.  `key` is the deduplication identity: it is the SHA-1
of the normalized prompt plus the ordered tool sequence (lower-cased, absolute
paths collapsed, UUID/hash/timestamp/number tokens replaced by placeholders,
punctuation folded, whitespace collapsed).  Because the hash is deterministic,
`put()` upserts on it: a repeated identical workflow does **not** create a
second row, it increments `hit_count` and refreshes `updated_at` and
`confidence` instead.

KnowledgeStore
--------------
All methods are `async` and run on a single SQLite connection guarded by an
asyncio lock; writes are committed per call.

    ks = KnowledgeStore(path="~/.system/knowledge.db")     # opens/creates the DB
    await ks.put(entry)                  -> Entry          # upsert by key, write-through commit
    await ks.get(query, k=5)             -> List[Entry]    # hybrid search, top-k
    await ks.decay(stale_days=30)        -> int            # rows aged out, returns count decayed
    await ks.stats()                     -> Stats          # entry_count, by_kind, coverage, last_ingest

`put()` accepts a dict with any subset of the schema fields; `id`, `created_at`,
`updated_at` and `hit_count` are filled in when omitted, `confidence` is seeded
from the hit count, and `tags` defaults to `[]`.  `get()` is hybrid: a keyword
pass over `key` tokens and `value` terms is fused with a dense-embedding cosine
pass over `value`, weighted 0.4/0.6, filtered by optional `kind`/`tags`, and the
top `k` (default 5) entries are returned.  Results are injected into the planner
prompt as a `## Prior successful approaches` block via `planner_block()` /
`augment_planner_prompt()`.  Reads never hit the network; the connection is
reopened lazily only if the DB file is replaced out-of-band.

`decay(stale_days=30)` multiplies `confidence` by 0.5 for every row whose
`updated_at` is older than `stale_days`, clamps at 0.0, and deletes rows that
fall below 0.05; it returns the number of rows decayed.  It is safe to call
repeatedly and is invoked nightly by the maintenance job.

`stats()` returns:
    entry_count  int           # rows in entries
    by_kind      Dict[str,int] # counts per 'pattern'|'fact'|'fix'|'preference'
    coverage     float         # fraction of distinct key tokens seen >= 2 times
    last_ingest  str           # ISO-8601 timestamp of the most recent put

CLI (cli.py)
------------
    kb put --kind pattern --key "<key>" --value "<text>" [--tags a,b]   # capture one record
    kb get --q "<text>" [--kind fix] [--k 5]     # prints top-k matching entries
    kb decay [--stale-days 30]                   # decays stale confidence, prints count
    kb stats                                     # prints entry_count, by_kind, coverage, last_ingest
    kb export --format json                      # dumps the table as JSON

Seeding
-------
On first run (empty `entries` table) the store is seeded with 3 bootstrap
entries derived from today's 331 tasks, one per kind, so the store is never
empty on first retrieval:
    1. `pattern`  — the top recurring task type across the 331 tasks, with its
       dominant tool chain as `value`.
    2. `fact`     — the average payload size observed across the 331 tasks.
    3. `fix`      — the most-used tool chain, recorded as the canonical fix
       sequence.
Each bootstrap entry carries `hit_count` prefilled from the observed frequency,
`confidence` 0.6, and `source_task_id` pointing at the aggregate task batch.
Seeding is idempotent: keys already present are folded into their existing rows
(incrementing `hit_count`) rather than re-appended.