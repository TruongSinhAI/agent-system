# Task Outcome Classification

## Soft failure rule

A task is classified **`success_only_if`** ALL of the following hold:

1. output is non-empty
2. no tool returned an error AND no tool was retried
3. no fallback path was taken
4. duration < 3x the median duration for that task signature

If any condition fails, the task is classified **`degraded`** and logged to `metrics/degraded.jsonl` with a reason code.

## Reason codes

| Code | Condition |
| --- | --- |
| `empty_output` | output was empty |
| `retried_tool` | a tool returned an error or was retried |
| `fallback_path` | a fallback path was taken |
| `slow_path` | duration >= 3x median for the task signature |

A task may carry more than one reason code; all that apply are recorded.

## Reporting

Degraded tasks must not count toward the headline success rate. Report both:

- `hard_success_rate` — successes over all tasks (degraded included in the denominator)
- `clean_success_rate` — successes over tasks that were not degraded