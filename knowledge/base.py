Auto-ingest pipeline for the knowledge base.

Runs as a post-hook at the end of every successful task.  The hook performs
*write-through capture*: it persists one record per task into
`knowledge/entries.jsonl` and updates the in-memory inverted index before the
hook returns, so a crash after the task never loses the record.

Record shape
------------
    {
        "task_signature": "9f2c1d4e6b7a8c3d5e0f1a2b4c6d8e0f1a2b3c4d",
        "tools_used":     ["read_file", "edit_file", "shell"],
        "duration_ms":    18422,
        "token_cost":     7314,
        "output_schema":  {"format": "csv", "rows": 128, "columns": ["id", "name"]},
        "timestamp":      "2025-06-02T09:14:51Z"
    }

`task_signature` is the SHA-1 of the normalized prompt plus the ordered tool
sequence (lower-cased, absolute paths collapsed, UUID/hash/timestamp/number
tokens replaced by placeholders, punctuation folded, whitespace collapsed).
Because the hash is deterministic, a repeated identical workflow does **not**
create a second record: it increments `hit_count` on the existing entry and
refreshes its recency, duration and token aggregates instead.

KnowledgeBase
-------------
    kb = KnowledgeBase()                 # or KnowledgeStore()
    kb.add(entry)                        -> Entry        # write-through append + index
    kb.query(signature, k=3)             -> List[Entry] # top-k similar past successes
    kb.stats()                           -> Stats        # entry_count, coverage, last_ingest
    kb.ingest(task_result)               -> List[IngestDecision]

`query()` scores candidates by inverted-index overlap over `task_signature`
tokens, weighted by tool-sequence prefix match, and returns the top `k`
(default 3) entries; results are injected into the planner prompt as a
`## Prior successful approaches` block via `planner_block()` /
`augment_planner_prompt()`.  Retrieval never touches disk: the index is held in
memory and rebuilt lazily only if `entries.jsonl` is modified out-of-band.

`stats()` returns:
    entry_count  int    # lines in knowledge/entries.jsonl
    coverage     float  # fraction of distinct task_signature tokens seen >= 2 times
    last_ingest  str    # ISO-8601 timestamp of the most recent capture

CLI (cli.py)
------------
    kb stats                 # prints entry_count, coverage, last_ingest
    kb query "<text>"        # prints top-k similar past successes for <text>

Seeding
-------
The store is backfilled from the last 7 days of task logs on first run; the
expected backfill volume is 684 records.  Backfill is idempotent: signatures
already present are folded into their existing entries rather than re-appended.