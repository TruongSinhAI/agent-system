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
    await ks.seed(min_occurrences=3)     -> SeedReport     # manual KBSeeder run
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

`seed()` is a thin synchronous-looking facade over `KBSeeder.seed_from_traces()`
(see below); it returns a `SeedReport` with `clusters`, `promoted`, `skipped`
and `backfilled_from` so callers can log or assert on the run.

`stats()` returns:
    entry_count  int           # rows in entries
    by_kind      Dict[str,int] # counts per 'pattern'|'fact'|'fix'|'preference'
    coverage     float         # fraction of distinct key tokens seen >= 2 times
    last_ingest  str           # ISO-8601 timestamp of the most recent put

KBSeeder
--------
The seeder is the only writer of promoted entries.  It reads captured episodes
(the raw trace log the post-hook appends to, not the `entries` table), clusters
them, and promotes recurring clusters.

    class KBSeeder:
        def __init__(self, store: KnowledgeStore, traces_path: str = "~/.system/traces.jsonl",
                     window_days: int = 7): ...

        async def seed_from_traces(self, min_occurrences: int = 3) -> SeedReport: ...

Clustering is by prompt-hash similarity, not exact hash equality: two episodes
land in the same cluster when the Jaccard similarity of their normalized
prompt token sets is `>= 0.8` (tokens are produced by the same normalizer used
for `key`, so case, punctuation, paths and numeric/UUID tokens are already
folded).  Similarity is computed against the cluster centroid token set, and
clusters are grown greedily in trace order so the result is deterministic for a
given trace file.

Any cluster seen `min_occurrences` (default 3) or more times is promoted into a
durable KB entry with the following schema:

    {
        "id":                 "<uuid4>",
        "pattern":            "<canonical prompt signature for the cluster>",
        "canonical_solution": "<merged tool sequence / payload shared by the cluster>",
        "source_episode_ids": ["<episode id>", ...],   # every member episode
        "hit_count":          <cluster size>,
        "created_at":         "<ISO-8601, earliest member timestamp>",
        "last_validated":     "<ISO-8601, latest member timestamp>"
    }

Promotion goes through `store.put()`: `pattern` becomes `key`/`value`,
`kind` is `pattern`, `source_episode_ids[0]` becomes `source_task_id`,
`confidence` is derived from `hit_count`, and `last_validated` is written to
`updated_at`.  Because `put()` upserts on the deterministic key, re-running the
seeder over an overlapping window folds into the existing row (incrementing
`hit_count`) instead of duplicating it.  Clusters below `min_occurrences` are
skipped and reported in `SeedReport.skipped`.

The seeder runs on a nightly cron (02:00 local) alongside the maintenance job,
immediately before `decay()`, and is also exposed for manual invocation as
`kb.seed()` / `kb seed`.  On first run it backfills the last 7 days of traces
(`window_days=7`), which is what brings the KB off 0 entries; after that each
nightly run only sees the trailing window and is effectively incremental.

CLI (cli.py)
------------
    kb put --kind pattern --key "<key>" --value "<text>" [--tags a,b]   # capture one record
    kb get --q "<text>" [--kind fix] [--k 5]     # prints top-k matching entries
    kb seed [--min-occurrences 3] [--window-days 7]   # runs KBSeeder, prints SeedReport
    kb decay [--stale-days 30]                   # decays stale confidence, prints count