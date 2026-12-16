## Replay regression harness

A replay harness pins current behaviour so prompt, rule, and model changes can be measured instead of argued about.

### `replay build`

Snapshots the last 30 days of tasks into `data/eval/golden_set.jsonl`. One JSON object per line:

```json
{
  "id": "2024-06-11T09:14:02Z-7f3a",
  "captured_at": "2024-07-11T00:00:00Z",
  "category": "billing-refund",
  "input": { "prompt": "...", "context": { } },
  "expected_tool_calls": [
    { "tool": "lookup_order", "args": { "order_id": "8812" } },
    { "tool": "issue_refund", "args": { "order_id": "8812", "amount_cents": 4900 } }
  ],
  "expected_outcome": { "status": "resolved", "reply_contains": ["refunded"] }
}
```

The window is rolling: each `replay build` overwrites the set from the trailing 30 days, so the golden set tracks what the system actually does rather than what someone remembered. Pass `--days N` to widen or narrow the window, and `--out PATH` to write somewhere other than the default.

### `replay run [--set golden]`

Re-executes every case against the current prompt/rule/model configuration in sandbox mode: tools are stubbed, no side effects escape, and the real tool layer is replaced by a recorder that captures the emitted call sequence.

Reports three things:

- **Overall pass rate** — cases where the tool-call sequence and outcome both match.
- **Per-category pass rate** — the same number bucketed by `category`, which is where regressions actually show up (a prompt tweak that costs 2 points overall may cost 30 in one category).
- **Diff of any changed tool-call sequence** — for each failing case, the expected vs. actual calls, aligned, with insertions, deletions, and argument changes marked.

```
replay run --set golden

  overall      187/194  96.4%
  by category  billing-refund      41/44  93.2%
               account-merge       38/38  100.0%
               shipping-delay      62/64  96.9%
               cancellation        46/48  95.8%

  FAIL billing-refund 2024-06-14T15:02:11Z-b1c9
    expected  2. issue_refund(order_id=8812, amount_cents=4900)
    actual    2. escalate_to_human(order_id=8812)
              ~ issue_refund was replaced by escalate_to_human
```

`--set` selects a set by name from `data/eval/`; `golden` is the default. Other sets (for example a hand-curated `edge_cases.jsonl`) run through the same path.

### `replay gate --min-pass 0.95`

Runs the golden set and exits non-zero when the overall pass rate falls below the threshold. Intended to run in CI before any prompt or rule change is merged, so a change that trades one category for another cannot land on a green overall number alone.

```
replay gate --min-pass 0.95   # exit 0 pass, exit 1 regression
```

Exit code is the only contract; the report still prints to stdout for the CI log. `--min-category-pass` is available if a per-category floor is wanted in addition.

### Daily summary wiring

`replay run` is invoked as part of the daily summary and contributes one line:

```
regression: 96.4% (187/194) golden
```

The line carries the score and the case count only. Per-category detail and diffs stay in the `replay run` output; the summary is a trend surface, not a debugging surface.