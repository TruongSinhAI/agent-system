# Knowledge Base Hook (Post-Execution Artifact Extraction)

## Purpose

After every **successful** task completes, the agent extracts reusable artifacts and persists them to a local knowledge base (KB). At the start of every subsequent task, the KB is queried by fuzzy match on the task signature, and any matched entries are injected into the planner prompt as a `Prior successful approach` block.

---

## 1. Store

- **Path:** `data/kb/entries.jsonl`
- **Format:** JSON Lines — one entry per line, append-only.
- **Rationale:** JSONL allows cheap appends, crash-safe partial writes, and easy migration to SQLite later without changing the entry schema.

### Entry schema

```json
{
  "key": "sha1(task_signature + normalized_content)[:16]",
  "task_signature": "deploy::service::restart-rolling",
  "content": "kubectl rollout restart deploy/<svc> -n <ns> && kubectl rollout status ...",
  "source_task_id": "task_2024_0517_003912",
  "hit_count": 0,
  "last_used": null,
  "confidence": 0.5,
  "created_at": "2024-05-17T09:12:44Z"
}
```

| Field | Type | Notes |
|---|---|---|
| `key` | str | Stable dedupe id; identical `(task_signature, content)` collapses into one entry. |
| `task_signature` | str | Normalized `domain::object::action` triple, lowercased, punctuation stripped. |
| `content` | str | The extracted artifact (see §2). |
| `source_task_id` | str | Task that produced this entry — used for provenance and rollback. |
| `hit_count` | int | Number of times this entry was retrieved **and acted upon**. |
| `last_used` | ISO-8601 str \| null | Timestamp of most recent successful injection/use. |
| `confidence` | float 0.0–1.0 | Starts at `0.5`; `+0.1` per successful reuse, `-0.15` per task where the injected approach failed or was overridden. Clamped to `[0.05, 0.99]`. |
| `created_at` | ISO-8601 str | Immutable. |

---

## 2. What gets extracted

The post-execution hook runs three extractors over the completed task trace. Each extractor emits **zero or more** entries; a task may produce several.

### (a) Winning prompt / tool-call sequence
For signatures that recur (observed ≥ 2 times, or matching an existing entry):
- The final prompt text the planner converged on.
- The ordered tool-call sequence that succeeded, with arguments templated: literal values replaced by `{{param_name}}` placeholders.
- Short-circuits taken (e.g. "skipped lint because file is <20 lines").

```json
{"task_signature": "etl::csv::load-to-warehouse",
 "content": "sequence: [read_file({{path}}), infer_schema, df.to_sql({{table}}, if_exists='append')]; prompt: 'Load the CSV at {{path}} into {{table}}, preserving column order.'"}
```

### (b) Resolved parameters
Concrete values discovered during execution, keyed by the parameter name they fill:
- API endpoints / base URLs, auth header shapes.
- File paths and directories that actually existed.
- Account IDs, project IDs, tenant IDs, region codes.
- Config values (timeouts, retry counts, feature flags, model names).

Stored as `params::<task_signature>::<param_name>` so they can be substituted into templated sequences from (a).

### (c) Environment quirks and workarounds
- Non-obvious failures and the fix applied (e.g. "must set `PYTHONHASHSEED=0`", "container needs `--shm-size=1g`").
- Ordering constraints discovered ("`pip install -e .` before `pytest`, else plugin not registered").
- Latency/perf notes and known-flaky steps.

Stored under `quirk::<task_signature>::<short_slug>`.

---

## 3. Hook contract

```
on_task_complete(task_trace):
    if task_trace.status != SUCCESS:
        return                      # failures are not extracted
    signature = normalize(task_trace.signature)
    entries   = []
    entries  += extract_sequence(task_trace, signature)   # (a)
    entries  += extract_params(task_trace, signature)     # (b)
    entries  += extract_quirks(task_trace, signature)     # (c)
    for e in entries:
        e.key          = sha1(signature + normalize(e.content))[:16]
        e.created_at   = now_utc()
        e.confidence  ?= 0.5
        kb.upsert(e)                                    # merge on key
    kb.compact()                                        # optional, see §5
```

- **Idempotent:** re-running the hook for the same task updates `hit_count`-independent fields only; no duplicate lines.
- **Non-blocking:** extraction failures are logged and swallowed — a KB error must never fail a completed task.
- **Redaction:** values matching secret patterns (`sk-*`, `ghp_*`, `AKIA*`, `Bearer `, `password=`, JWT-shaped strings) are replaced with `{{REDACTED:<param_name>}}` before the entry is written. Parameter *names* are always kept; only values are masked.

---

## 4. Retrieval and planner injection

At **task start**, before planning:

1. Normalize the incoming task description into a candidate `task_signature`.
2. Fuzzy-match against stored signatures — token-set ratio plus token-order prefix bonus; threshold `0.72`.
3. Rank candidates by `0.6 * similarity + 0.25 * confidence + 0.15 * min(hit_count, 10)/10`.
4. Take top **3** entries, dedupe by `key`, drop any with `confidence < 0.2`.
5. Substitute `{{param_name}}` placeholders using values already resolved for this task (if any).
6. Inject into the planner prompt. On task completion, bump `hit_count` and `last_used` for entries the planner actually referenced; adjust `confidence` per §1.

### Injected block

```
## Prior successful approach
These approaches were extracted from previously completed tasks.
Treat them as hints, not constraints — deviate if the current context differs.

1. [conf 0.85, used 4x] etl::csv::load-to-warehouse  (task_2024_0517_003912)
   sequence: [read_file({{path}}), infer_schema,
              df.to_sql({{table}}, if_exists='append')]
   resolved params: table=stg_events, batch_size=5000

2. [conf 0.60, used 1x] etl::csv::load-to-warehouse  (task_2024_0602_001140)
   quirk: warehouse rejects >10k-row batches; chunk before to_sql
```

The block is omitted entirely when no entry clears the threshold, so the planner prompt is unchanged for novel tasks.

---

## 5. Maintenance

- **Compaction:** when `entries.jsonl` exceeds 5 MB or 5,000 lines, rewrite the file keeping the highest-`confidence` entry per `