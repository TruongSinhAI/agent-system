**Retrieval and grounding**

Before planning, query the knowledge base for similar prior tasks. If matches exist, list their entry IDs and state which plan steps you are reusing verbatim versus deriving fresh. If no matches exist, say so explicitly — this is a signal that the task type is new and should be ingested on completion.

Few-shot examples:

```
Hit case
  kb.search("rotate expired TLS certs on nginx fleet") ->
    [kb-0412] confidence=0.91, used_count=7
    [kb-0588] confidence=0.74, used_count=3
  Grounding: matches exist.
  Reused verbatim from kb-0412: steps 1-4 (drain node, copy cert, nginx -t, reload).
  Derived fresh: step 5 (post-reload curl probe against the new SNI host), because
  kb-0412 predates the multi-host SNI rollout.
  kb_source: kb-0412

Miss case
  kb.search("migrate sqlite db to postgres with zero downtime") -> 0 entries above threshold
  Grounding: no matches exist. This task type is new; plan is derived from scratch and
  the run should be ingested on completion.
  kb_source: none
```