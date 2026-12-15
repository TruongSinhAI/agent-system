Auto-ingest pipeline for the knowledge base.

Runs as a post-hook at the end of every successful task.  The hook performs
*write-through capture*: it persists one record per task into
`knowledge/entries.jsonl` and updates the in-memory inverted index before the
hook returns, so a crash after the task never loses the record.  The store
starts empty (0 entries), so nothing is retrievable until the first capture or
the seed pass below has run.

Record shape
------------
    {
        "id":              "e7a1c0f4-9b2d-4f6a-8c3e-1d5b7a9f2e40",
        "kind":            "workflow",
        "task_signature":  "9f2c1d4e6b7a8c3d5e0f1a2b4c6d8e0f1a2b3c4d",
        "content":         "read_file -> edit_file -> shell; csv export, 128 rows",
        "source_task_id":  "t-2025-06-02-0142",
        "created_at":      "2025-06-02T09:14:51Z",
        "hits":            1,
        "confidence":      0.62
    }

`task_signature` is the SHA-1 of the normalized prompt plus the ordered tool
sequence (lower-cased, absolute paths collapsed, UUID/hash/timestamp/number
tokens replaced by placeholders, punctuation folded, whitespace collapsed).
Because the hash is deterministic, `add()` deduplicates on it: a repeated
identical workflow does **not** create a second record, it increments `hits`
on the existing entry and refreshes its recency and `confidence` instead.

KnowledgeStore
--------------
    ks = KnowledgeStore()                                  # empty store
    ks.add(entry)                        -> Entry          # write-through append + index, dedup by signature
    ks.retrieval(query, k=5)             -> List[Entry]    # semantic + keyword, top-k
    ks.stats()                           -> Stats          # entry_count, coverage, last_ingest
    ks.export(format="json")             -> str

`add()` accepts the dict shape above; `id`, `created_at` and `hits` are filled
in when omitted, and `confidence` is seeded from the hit count.  Retrieval is
hybrid: a keyword pass over the in-memory inverted index (signature tokens and
content terms) is fused with a dense-embedding cosine pass over `content`,
weighted 0.4/0.6, and the top `k` (default 5) entries are returned.  Results
are injected into the planner prompt as a `## Prior successful approaches`
block via `planner_block()` / `augment_planner_prompt()`.  Retrieval never
touches disk: the index is held in memory and rebuilt lazily only if
`entries.jsonl` is modified out-of-band.

`stats()` returns:
    entry_count  int    # lines in knowledge/entries.jsonl
    coverage     float  # fraction of distinct task_signature tokens seen >= 2 times
    last_ingest  str    # ISO-8601 timestamp of the most recent capture

CLI (cli.py)
------------
    kb add --text "<text>"               # capture one record from raw text
    kb query --q "<text>"                # prints top-k similar entries (k=5)
    kb stats                             # prints entry_count, coverage, last_ingest
    kb export --format json              # dumps the store as JSON

Seeding
-------
The store is seeded on first run with the 20 most frequent task signatures
observed across today's 837 tasks, one entry per signature, with `hits`
prefilled from the observed frequency and `kind` inferred from the dominant
tool sequence.  Seeding is idempotent: signatures already present are folded
into their existing entries rather than re-appended.