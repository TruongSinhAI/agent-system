## Canary Suite

`canary run --suite core` executes 12 curated synthetic tasks — one per critical tool/dependency — every 30 minutes, writing results to `canary/results.jsonl`.

The suite covers each critical tool and dependency with one task each, including deliberate edge cases: empty input, timeout, and malformed payload.

`canary status` renders a dashboard widget with a green/amber/red dependency matrix.

Failures are wired into the same alerting pipeline as real tasks.