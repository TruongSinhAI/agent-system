# `premortem` Agent

## Trigger

Invoke before any task tagged `high_risk`, or before any task whose cluster has **>1 prior failure**.

## Inputs

- Full task spec
- Top-5 KB precedents for the task's cluster

## Output

A JSON list of 3–5 anticipated failure modes, each shaped as:

```json
{
  "mode": "…",
  "likelihood": "…",
  "early_signal": "…",
  "mitigation": "…"
}
```

## Downstream contract — executor

- The executor receives these modes as a `## Watch list` block.
- The executor's final report **must** include a `watchlist_status` field confirming each mitigation was satisfied.

## Logging

Log every triggered watchlist item, and whether its `early_signal` actually appeared, to `knowledge/premortems.jsonl`.

## Scoring

Score the agent's precision weekly.