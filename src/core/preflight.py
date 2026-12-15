## Pre-Flight Knowledge Retrieval (Mandatory)

Before any task is executed, the agent **must** perform a pre-flight retrieval pass against the knowledge base (KB). This step is non-optional and blocks task execution until it completes.

### 1. Retrieval Procedure

1. **Extract intent** — Normalize the task intent into a retrieval query string (objective + constraints + domain keywords).
2. **Embed** — Generate an embedding for the query and compute its `query_embedding_hash`.
3. **Query** — Retrieve the top-k = **3** nearest entries from the KB by cosine similarity.
4. **Threshold** — Evaluate each hit against the similarity threshold **0.85**.

### 2. Context Injection

For every hit with `similarity > 0.85`, inject the entry into the planning context as a dedicated block placed **before** the plan is drafted:

```
## Prior successful approach
<retrieved KB entry content>
(source: <entry_id> | similarity: <score>)
```

Multiple qualifying hits are injected in descending similarity order. The planning step must explicitly consider — and either adopt or justify deviation from — the injected prior approach.

### 3. Structured Logging

Emit exactly one `retrieval_event` record per task, regardless of outcome:

```json
{
  "event": "retrieval_event",
  "task_id": "<task_id>",
  "query_embedding_hash": "<hash>",
  "top_similarity": 0.0,
  "hit": false,
  "entry_ids": [],
  "used_in_plan": false,
  "timestamp": "<ISO-8601>"
}
```

Field definitions:

| Field | Meaning |
|---|---|
| `query_embedding_hash` | Stable hash of the query embedding used for the retrieval |
| `top_similarity` | Highest similarity score among the top-3 results |
| `hit` | `true` if any result exceeded the 0.85 threshold |
| `entry_ids` | IDs of all results above the threshold |
| `used_in_plan` | `true` only if an injected block actually influenced the final plan |

### 4. Miss Handling — `kb_gap_queue`

On a miss (`hit == false`, i.e. no result exceeded 0.85):

- Enqueue the **task intent** into the `kb_gap_queue` for later manual or LLM-assisted authoring.
- The enqueue payload includes the task intent, `query_embedding_hash`, `top_similarity`, and `task_id`.
- A miss **does not** block task execution; the task proceeds without a `## Prior successful approach` block.
- The `kb_gap_queue` is drained periodically into authoring candidates, prioritized by frequency of repeated misses.