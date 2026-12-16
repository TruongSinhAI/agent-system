## Post-Task Reflection (mandatory)

After any task completes, the agent writes exactly one reflection record:

```
{
  "task_type": <string>,
  "tools_used": [<tool, ...>],
  "duration_ms": <int>,
  "tokens": <int>,
  "retries": <int>,
  "reusable_insight": <string>
}
```

## Promotion Rule

If the same `task_type` appears **>= 3 times** in a rolling **7-day** window, auto-generate a `pattern` knowledge entry from those reflections and attach it to the task prompt for that `task_type` going forward.

## Exceptions & Limits

- Skip reflection entirely for tasks flagged `trivial`.
- Cap reflection writes at **20/day** to avoid store bloat.