## Post-Task Verification Gate

A task is not `success` when its execution step returns; it is `success` only when execution returns **and** a signature-appropriate assertion passes.

### Verification assertions (by tool signature)

| Signature | Assertion |
|---|---|
| `file_write` / `file_edit` | Output file exists at the target path and is non-empty (size > 0). |
| `api_call` | Response status is 2xx **and** the payload satisfies the endpoint's expected schema (required keys present, types match). |
| `sql_query` | Row count equals the expected count, or falls within the declared tolerance band if the task specifies one. |
| `llm_generation` | A cheap self-check prompt runs against the output and returns `pass` (single short-horizon check, no second full generation). |
| `shell_exec` | Declared exit code is 0 and, where a path is declared, that path exists. |

Tasks with no declared assertion run the weakest applicable default: existence-and-non-empty for file targets, 2xx for network targets.

### Scoring

- Tasks that pass execution but fail verification are recorded in a separate counter, `success_unverified`, and are **excluded** from the headline success rate.
- Headline success rate = `success / (success + failed + success_unverified)`.
- A `success_unverified` task that later passes its assertion is reclassified into `success` and removed from `success_unverified`.
- A `success_unverified` task that exhausts its retry budget is reclassified as `failed`.

### Backfill

The counter is backfilled across today's 711 tasks: each is re-scored against its signature's assertion. Tasks already recorded as `success` that cannot be re-asserted (no retained output, no retained response, no stored row count) are moved into `success_unverified` rather than left in `success`, so the headline rate never includes a task whose verification was never observed.