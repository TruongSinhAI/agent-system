# Task Planner — Retrieval Pre-Step

Before planning, the planner performs a knowledge lookup against `knowledge/base.jsonl`:

1. **Embed** the task text and query the knowledge base.
2. **Select top-3** entries by similarity score.
3. **If top score > 0.7**: inject that entry's `reusable_snippet` and `steps` into the planner prompt as a `proven approach` block, and record the entry `id` in the trace so `hit_count` increments for that entry.
4. **If no entry scores above 0.7**: tag the trace `knowledge_gap: true`.

```
proven_approach_block:
  id: <entry.id>
  reusable_snippet: <entry.reusable_snippet>
  steps: <entry.steps>

trace:
  knowledge_hit: <entry.id | null>
  knowledge_gap: <true | false>
  hit_count: increment(entry.id) when knowledge_hit is set
```