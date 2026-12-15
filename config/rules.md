## Repetition and caching

1. **Cached execution.** If an incoming task signature matches an entry in
   `knowledge/base.jsonl` with score >= 0.85, and that entry has been hit >= 5
   times with 0 retries, execute the cached tool sequence directly and skip
   planning.
2. **Memoization.** Memoize idempotent read-only tool calls with a 15-minute
   TTL, keyed on `(tool, args_hash)`.
3. **Observability.** Log a `cache_hit` metric on every cached or memoized
   execution so the hit rate is visible in `agent report --slo`.

Metric that justifies this rule: `cache_hit`.

Any rule added to this file must name the metric that justifies it.