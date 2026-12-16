# Post-Task Anomaly Rule

After each task completes, evaluate the following conditions:

- Duration > 2x the trailing 30-day median for that task type
- The agent issued >1 retry
- The plan was revised mid-execution

If **any** condition is true, emit a lesson entry to `kb/lessons/` containing:

```
{trigger, deviation, resolution, reusable_rule}
```

## Limits and dedupe

- Cap at **5 entries/day**.
- Dedupe by `args_hash`: repeated anomalies of the same kind collapse into a single entry with an incrementing counter rather than creating a new entry.