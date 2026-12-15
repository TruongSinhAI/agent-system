# Daily Digest Agent

## Purpose

Runs once per day, reads the knowledge store and metrics, clusters recurring task patterns, and emits concrete change proposals to `proposals/*.md`. Proposals wait in an approval queue; approved ones are appended to `config/rules.md` with the originating entry IDs cited.

## Inputs

| Source | Read as | Used for |
| --- | --- | --- |
| `store/entries/*.md` | knowledge store | observed task patterns, failure notes |
| `metrics/*.json` | run metrics | frequency, duration, retry and failure counts |
| `config/rules.md` | existing rules | dedupe against rules already in force |
| `proposals/*.md` | open proposals | dedupe against proposals already pending |

## Pipeline

1. **Collect** — load all store entries and metrics for the trailing 24h window.
2. **Cluster** — group entries by task signature (task type + failing step + error class). A cluster qualifies when it holds at least 3 entries or at least 5 metric records.
3. **Score** — rank clusters by `count × failure_rate`, descending. Emit at most 5 proposals per run.
4. **Propose** — for each qualifying cluster, write one `proposals/<YYYY-MM-DD>-<slug>.md`.
5. **Queue** — register the proposal id in `proposals/QUEUE.md` with status `pending`.
6. **Apply** — on `proposal approve <id>`, append the proposal's change block to `config/rules.md`. On `proposal reject <id>`, set status to `rejected` and leave the file in place for audit.

## Proposal file format

```markdown
---
id: 2024-05-14-retry-storm-on-429
status: pending
created: 2024-05-14T06:00:00Z
kind: prompt-tweak | new-rule | code-fix
confidence: 0.72
---

## Observed pattern

One sentence naming the pattern, in terms of what the agent did and what broke.

## Supporting entries

- store/entries/2024-05-02-1131.md
- store/entries/2024-05-07-0914.md
- store/entries/2024-05-11-2203.md
- metrics/2024-05-13.json#run-8841

## Evidence

- 14 runs, 9 failed on the same step
- mean retries per run: 6.2
- error class: `http_429`

## Proposed change

<kind: new-rule>

Retry 429 with exponential backoff capped at 3 attempts, then hand off to the
dead-letter queue instead of re-entering the task loop.

## Rules impact

Appends to `config/rules.md` under "Retries". Cites the entry IDs above.
```

## Approval queue

`proposals/QUEUE.md` is a flat list, newest first:

```markdown
| id | kind | status | created |
| --- | --- | --- | --- |
| 2024-05-14-retry-storm-on-429 | new-rule | pending | 2024-05-14 |
```

## CLI actions

```
proposal list                 # pending proposals, ranked by score
proposal show <id>            # print the proposal file
proposal approve <id>         # append to config/rules.md, mark approved
proposal reject <id>          # mark rejected, keep file for audit
```

`approve` is idempotent: approving an already-approved id is a no-op that reports the existing rule. `approve` on a missing id exits non-zero and lists the nearest pending ids.

## Append to `config/rules.md`

Approved proposals are appended, never edited in place:

```markdown
## Retries

<!-- rule: 2024-05-14-retry-storm-on-429 | approved 2024-05-14 -->
Retry 429 with exponential backoff capped at 3 attempts, then hand off to the
dead-letter queue instead of re-entering the task loop.
Source entries: store/entries/2024-05-02-1131.md, store/entries/2024-05-07-0914.md, store/entries/2024-05-11-2203.md
```

The trailing `Source entries:` line is mandatory. A rule without cited entry IDs is rejected by the writer.

## Guardrails

- Never append a rule whose text duplicates an existing rule after whitespace and case folding.
- Never emit more than 5 proposals per run; overflow clusters roll into the next run.
- `code-fix` proposals carry a diff, not prose, and are never auto-applied — they require an explicit `proposal approve`.
- The agent writes only to `proposals/` and, on approval, to `config/rules.md`. It does not mutate store entries or metrics.