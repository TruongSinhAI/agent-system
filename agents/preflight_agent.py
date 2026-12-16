PREFLIGHT AGENT

Invoked before task execution.

1. Embeds the incoming task into the knowledge base vector space.
2. Retrieves the top-3 nearest knowledge base entries by cosine similarity.
3. Injects those entries into the prompt as a `RELEVANT PRIOR WORK` block.
4. If the best match exceeds 0.92 similarity, returns the cached execution plan instead and skips re-planning.
5. Logs hit/miss and latency saved per invocation to the knowledge base.