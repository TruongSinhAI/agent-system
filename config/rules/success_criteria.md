# Task Outcome Rules

## No Silent Success

A task counts as **successful** only if all of the following hold:

- **(a) Schema validation** — the output validates against the task's declared schema.
- **(b) Non-empty artifacts** — all expected artifacts and fields are non-empty.
- **(c) No swallowed failures** — no tool call returned an error or an empty result that was swallowed.

If any condition fails, the task is not a success.

## Degraded Outcome

Log partial results as `outcome='degraded'` rather than `outcome='success'`.

## Dashboard

Surface the degraded count next to the success rate on the dashboard.