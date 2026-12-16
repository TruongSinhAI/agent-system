# Bootstrap Ingest — One-Time Knowledge Base Seeding

## 1. Purpose

Populate an empty knowledge base from three pre-existing sources so that task start has O(1) access to relevant prior knowledge. This runs exactly once (idempotent via content hashing) and is not part of the steady-state loop.

## 2. Output Layout

```
knowledge/
  INDEX.json
  entries/
    <entry_id>.json
```

Entry ids are deterministic: `k-<kind_prefix>-<sha1(content)[:12]>`. Kind prefixes: `TT` (task-type stats), `AS` (assertion), `EC` (edge case).

## 3. Entry Schema

```json
{
  "id": "k-TT-3f9c1a7b042e",
  "kind": "task_type_stats | assertion | edge_case",
  "trigger": ["median", "deploy", "rollback"],
  "content": { },
  "provenance": {
    "source": "task_logs | system_prompt | rules | seed",
    "locator": "logs/2024-*.jsonl#group=deploy",
    "ingest_run": "bootstrap-0001",
    "ingested_at": "2024-06-01T00:00:00Z"
  },
  "created_at": "2024-06-01T00:00:00Z"
}
```

`trigger` is the lookup key set; `content` is kind-specific (see §4–§6).

## 4. Source 1 — Task Logs (last 30 days)

1. Read `logs/*.jsonl`, filter to `ts >= now - 30d`.
2. Group records by `task_type`.
3. Per group compute:
   - `n` = record count
   - `median_duration_s` = median of `duration_s`
   - `p90_duration_s` = 90th percentile (kept for outlier context)
   - `tool_chain_histogram` = map of ordered tool sequence (joined by `->`, truncated to first 8 tools) to count, sorted desc
   - `top_chains` = first 5 histogram entries
4. Emit one entry per `task_type` with `kind: "task_type_stats"`, `trigger: [task_type, "median", "duration", "tool_chain"]`, and `content: {task_type, n, median_duration_s, p90_duration_s, tool_chain_histogram, top_chains, window_days: 30}`.
5. Groups with `n < 3` are still emitted but flagged `content.scarce: true` so downstream consumers discount them.

## 5. Source 2 — System Prompt + Rule Files

1. Read the system prompt and every file under `rules/`.
2. Split into discrete assertions: one per imperative sentence, bullet, or numbered clause. Strip numbering and leading connectives ("Do not", "Always", "When …").
3. Normalize each to `{statement, scope, negated}` where `negated` is true if the statement begins with a prohibition.
4. Derive `trigger` keywords from the assertion's noun phrases and any explicit conditionals (`when`, `if`, `before`, `after`).
5. Emit one entry per assertion with `kind: "assertion"`, `content: {statement, scope, negated, source_file}`, `provenance.locator: "<file>#line-<n>"`.

## 6. Source 3 — Hand-Authored Seed Edge Cases

10–15 entries, `kind: "edge_case"`, `content: {situation, resolution, why, recurrence_risk}`. Seed set:

1. Empty input directory — resolve as no-op success, not error.
2. Duplicate id on append — resolve by content-hash dedupe, keep first.
3. Zero-duration task log — exclude from median, count separately.
4. Tool chain longer than 8 steps — truncate histogram key, retain full chain in body.
5. Contradictory rules (always X vs. never X) — prefer the more specific scope.
6. Rule referencing a removed tool — mark `stale: true`, do not delete.
7. Task type appearing once — emit with `scarce: true`.
8. Non-UTF8 log line — skip line, increment `skipped` counter in ingest report.
9. Timestamp before epoch / clock skew — clamp to window boundary.
10. Unicode-normalized trigger mismatch — normalize NFKC on both write and lookup.
11. Index/entry drift (index points to missing file) — rebuild index from directory scan.
12. Orphan entry file (no index key) — re-derive triggers from content, re-add.
13. Concurrent ingest — single-writer lock on `knowledge/`, atomic rename per entry.
14. Very large histogram (long tail) — cap at 50 keys, fold remainder into `other`.
15. Partial write crash — entries are write-to-tmp then rename; index written last.

## 7. INDEX.json

```json
{
  "version": 1,
  "built_at": "2024-06-01T00:00:00Z",
  "ingest_run": "bootstrap-0001",
  "keywords": {
    "deploy": ["k-TT-3f9c1a7b042e", "k-EC-…"],
    "rollback": ["k-TT-3f9c1a7b042e", "k-AS-…"],
    "empty input": ["k-EC-…"]
  },
  "entry_count": 0,
  "counts_by_kind": {"task_type_stats": 0, "assertion": 0, "edge_case": 0}
}
```

Lookup at task start: tokenize the task description, NFKC-normalize, lowercase, look up each token in `keywords`, union the id lists, dedupe, read entries. Cost is O(tokens), independent of corpus size.

## 8. Idempotency and Reporting

- Re-running with unchanged sources produces identical ids and identical file bytes; the index is rebuilt, not appended.
- Emit `knowledge/INGEST_REPORT.json` with `{run, sources_read, entries_written, entries_skipped, skipped_lines, duration_ms}`.
- After successful run, mark `bootstrap-0001` complete; subsequent runs are no-ops unless `--force`.