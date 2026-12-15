# Auto-Extraction Pipeline

Runs automatically after **every successful task** (i.e., any task whose final status is `success`). The pipeline harvests reusable knowledge from the completed run and persists it into the knowledge base so subsequent tasks can benefit without re-deriving it.

## 1. Trigger

```
on_task_complete(task):
    if task.status != SUCCESS:
        return            # failures are handled by the error-avoidance extractor only
    run_extraction(task)
    capture_run_record(task)   # see §7 — append to data/knowledge/entries.jsonl
    if env("KB_CAPTURE", "0") == "1":
        capture_success(task.trace)   # see §8 — persist one KB entry per completed task
```

## 2. Parse Phase

From the completed task, extract the following four inputs:

| Input | Source | Notes |
|---|---|---|
| **Input** | `task.input` | Normalized request text + structured parameters |
| **Plan** | `task.plan` | Ordered step graph, dependencies, decision points |
| **Tool calls** | `task.trace[]` | Tool name, arguments, return value, latency, status |
| **Final output** | `task.output` | Result payload + any rendered artifacts |

## 3. Extract Phase

Produce reusable artifacts of four kinds:

- **`entity`** — named objects, schemas, identifiers, and their relationships observed in the input/output.
- **`parameter_default`** — argument values that were supplied or inferred and that produced a successful result; retained as candidate defaults for the originating tool.
- **`tool_sequence`** — the ordered subsequence of tool calls that satisfied the plan, including argument bindings between steps.
- **`error_avoidance_heuristic`** — preconditions, guard clauses, retries, or ordering constraints that prevented or recovered from a non-fatal error.

Each artifact is embedded into a dense vector via the configured embedding model before upsert.

## 4. Upsert Phase

Knowledge base entries use the schema:

```json
{
  "id": "kb_<uuid>",
  "key": "<stable, human-readable identifier>",
  "value": "<serialized artifact payload>",
  "kind": "entity | parameter_default | tool_sequence | error_avoidance_heuristic",
  "source_task_id": "<task.id>",
  "embedding": "<float[]>",
  "hit_count": 0,
  "last_used_at": null,
  "confidence": 0.0
}
```

### Deduplication rule

Before inserting, search the knowledge base for the nearest neighbors of the artifact embedding:

```
neighbors = kb.search(embedding, top_k=10)
for n in neighbors:
    if cosine_similarity(embedding, n.embedding) > 0.92:
        merge(n, artifact)      # union of value fields, max(confidence), refresh last_used_at
        n.hit_count += 1        # reinforce instead of inserting a near-duplicate
        kb.update(n)
        return
kb.insert(artifact)
```

- **Cosine similarity > 0.92** ⇒ treat as a near-duplicate: **merge and increment `hit_count`**; do **not** insert.
- **Cosine similarity ≤ 0.92** ⇒ insert as a new entry with `hit_count = 0`.

### Merge semantics

- `value`: deep-merge; scalar conflicts resolved in favor of the newer artifact, with `confidence` recomputed as a hit-count-weighted average.
- `source_task_id`: replaced with the most recent contributing task; prior provenance retained in `value.provenance[]`.
- `embedding`: refreshed to the merged centroid, re-normalized.
- `last_used_at`: set to the current timestamp on both merge and retrieval.

## 5. Retrieval

On task start, candidate artifacts are fetched by embedding similarity against the task input, ranked by

```
score = cosine_similarity * log(1 + hit_count) * confidence
```

and injected into the planner as hints. Retrieved entries have `hit_count` and `last_used_at` updated.

## 6. Failure Handling

- Extraction errors are non-fatal: the task result is committed first, extraction runs asynchronously, and any exception is logged and discarded.
- Entries whose `confidence` decays below threshold, or whose `last_used_at` exceeds the retention window, are eligible for pruning by the background compaction job.

## 7. Post-Task Capture Hook (`data/knowledge/entries.jsonl`)

In addition to the artifact upsert in §4, every task that completes with `status = success` is serialized as a single run record and appended to the append-only store at `data/knowledge/entries.jsonl`.

### Record shape

```json
{
  "entry_id": "<sha1(task_signature + tool_sequence)>",
  "task_signature": "<normalized task input signature>",
  "tools_invoked": ["<tool>", "..."],
  "prompt_template_used": "<template id>",
  "duration_ms": 0,
  "token_count": 0,
  "output_checksum": "<sha256 of task.output>",
  "embedding": "<float[]>",
  "captured_at": "<iso8601>"
}
```

The store is **append-only**: records are never rewritten in place, and the file is keyed by a SHA1 of `task_signature` + the ordered `tools_invoked` sequence, so a repeat of the same signature/tool sequence overwrites nothing and simply appends a new observation.

### API

```
KnowledgeStore.append(entry):
    entry.entry_id = sha1(entry.task_signature + "|".join(entry.tools_invoked))
    entry.embedding = embed(entry.task_signature)     # cached by signature
    append_jsonl("data/knowledge/entries.jsonl", entry)

KnowledgeStore.query(signature, k=5):
    q = cached_embed(signature)
    return top_k(cosine_similarity(q, e.embedding) for e in load_jsonl(...), k=k)
```

Embeddings are cached per `task_signature` so `query` never re-embeds a known signature; the cache is keyed by signature and holds the same float vector written into the record.

### Backfill

Before the next run, the store is seeded from the last **7 days** of task logs: every successful task in that window is replayed through `capture_run_record` and appended in chronological order. This guarantees the 0-entry store is non-empty at startup, so the first live task already has retrievable neighbors from `KnowledgeStore.query`.

## 8. Success Capture Writer (`capture_success`)

§7 appends a run record to the JSONL store; `capture_success(trace)` is the writer that persists every completed task as a **KB entry** in the knowledge base itself. Without it, no task ever reaches the KB: the store currently holds **0 entries** even though **669 tasks have succeeded**, so all institutional knowledge from those runs is being discarded.

### Writer

```
capture_success(trace):
    if env("KB_CAPTURE", "0") != "1":
        return                                  # disabled without code changes
    entry = {
        "task_type":           trace.task_type,
        "prompt_hash":         sha1(trace.prompt),
        "tool_call_sequence":  [c.tool for c in trace.calls],
        "duration_ms":         trace.duration_ms,
        "token_cost":          trace.token_cost,
        "retry_count":         trace.retry_count,
        "output_checksum":     sha256(trace.output),
    }
    kb.insert(entry)                             # one entry per completed task
```

### Fields

| Field | Meaning |
|---|---|
| `task_type` | Class of the completed task (e.g. `extract`, `refactor`, `query`) |
| `prompt_hash` | SHA1 of the prompt that produced the run — groups runs by prompt |
| `tool_call_sequence` | Ordered list of tool names invoked, in execution order |
| `duration_ms` | Wall-clock duration of the task |
| `token_cost` | Total tokens consumed (prompt + completion) |
| `retry_count` | Number of retries performed before the successful result |
| `output_checksum` | SHA256 of `task.output` — detects identical outputs across runs |

### Backfill

Scan the last **7 days** of execution logs and emit one entry per task through `capture_success`, in chronological order, so the KB is seeded with the 669 historical successes rather than starting empty:

```
for log in scan