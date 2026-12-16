# Retrieval-Augmented Task Planning

## 1. Retrieval Agent

A `RetrievalAgent` is injected into the planner as a pre-execution step. Before any task is
decomposed or executed, the agent queries the knowledge base and injects the result into the
planner's context.

### 1.1 Query construction

The query is built from two fields of the incoming task:

- `task_type` — exact-match filter over the KB index (`planner.task_type`).
- `task_description` — embedded and used for semantic similarity.

```python
def build_query(task: Task) -> Query:
    return Query(
        filter={"task_type": task.task_type},
        vector=embed(task.description),
        k=3,
    )
```

### 1.2 Retrieval

The agent retrieves the **top-3** KB entries under the `task_type` filter, ranked by cosine
similarity between the task embedding and the stored entry embedding.

```python
class RetrievalAgent:
    def __init__(self, kb: KnowledgeBase, threshold: float = 0.0):
        self.kb = kb
        self.threshold = threshold

    def retrieve(self, task: Task) -> RetrievalResult:
        hits = self.kb.search(build_query(task), k=3)
        hits = [h for h in hits if h.score >= self.threshold]
        return RetrievalResult(
            entries=hits,
            hit=len(hits) > 0,
            top_score=hits[0].score if hits else None,
        )
```

### 1.3 Injection into planner context

Retrieved entries are injected as a single context block labelled
`prior successful approach`, placed ahead of the task body so the planner conditions on it:

```
[prior successful approach]
1. (score 0.91) <entry.approach>
2. (score 0.84) <entry.approach>
3. (score 0.77) <entry.approach>
[/prior successful approach]
```

On a miss, the block is omitted entirely and the planner runs on its default prompt.

## 2. Trace logging

Every planned task emits a `kb_hit` flag on its trace record:

```python
trace.record({
    "task_id": task.id,
    "task_type": task.task_type,
    "kb_hit": result.hit,
    "kb_top_score": result.top_score,
    "kb_entries": [e.id for e in result.entries],
})
```

`kb_hit` is `true` when at least one entry is returned, `false` otherwise. The flag is written
before execution begins so it is present even if the task fails.

## 3. Metrics

Two aggregates are tracked over the trace stream:

- **Hit rate** — `count(kb_hit = true) / count(all tasks)`, reported overall and broken out by
  `task_type`.
- **Hit vs. miss comparison** — for the two cohorts, mean and p50/p95 of:
  - `latency_ms` (plan + execute wall time)
  - `token_cost` (prompt + completion tokens)

```python
def cohort_report(traces):
    hit  = [t for t in traces if t.kb_hit]
    miss = [t for t in traces if not t.kb_hit]
    return {
        "hit_rate": len(hit) / len(traces),
        "hit":  stats(hit,  ["latency_ms", "token_cost"]),
        "miss": stats(miss, ["latency_ms", "token_cost"]),
        "delta_latency": stats(hit, ["latency_ms"]).p50
                         - stats(miss, ["latency_ms"]).p50,
        "delta_tokens":  stats(hit,  ["token_cost"]).p50
                         - stats(miss, ["token_cost"]).p50,
    }
```

The KB is justified when the hit cohort shows lower token cost at comparable latency, or lower
latency at comparable token cost, with the delta reported per `task_type` so that a single
expensive task class does not mask the effect.