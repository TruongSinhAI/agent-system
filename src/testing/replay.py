# Golden Replay Regression Harness

A deterministic replay harness that freezes successful production tasks into a golden set, re-executes them against the current prompt/config, and fails CI on any behavioural drift.

## Commands

| Command | Purpose |
| --- | --- |
| `replay snapshot --since 7d` | Freeze N=50 stratified successful tasks into `tests/golden/*.json` |
| `replay run [--filter task_type]` | Re-execute the golden set against current prompt/config, diff, write `tests/golden/report.md` |
| `replay promote --id <id>` | Add a newly captured task to the golden set |

---

## 1. `replay snapshot --since 7d`

Freezes successful tasks from the task log into the golden set.

### Selection

1. **Window** — `--since 7d` selects tasks with `completed_at >= now - 7d`. Also accepts `--since <duration>` (e.g. `24h`, `30d`) or `--since <ISO-8601>`.
2. **Success filter** — only tasks with `status == success` and `tool_calls` fully resolved (no timeouts, no manual overrides).
3. **Stratification** — tasks are grouped by `task_type`. Allocation is proportional to volume, with a floor of 1 per observed `task_type` and a ceiling of 10 per `task_type`:

   ```
   quota(t) = clamp(round(N * count(t) / total), 1, 10)   # N = 50
   ```

   Residual slots after flooring are filled by largest fractional remainder, then by most-recent-first.
4. **Deduplication** — a task is skipped if a golden case with the same `input_hash` and `task_type` already exists.

### Artifacts

Each frozen case is written to `tests/golden/<task_type>/<id>.json`:

```json
{
  "id": "01JQZ8...",
  "task_type": "code_review",
  "captured_at": "2025-01-14T09:31:07Z",
  "source": {
    "run_id": "run_8f21c",
    "model": "…",
    "prompt_version": "v12",
    "config_hash": "sha256:…"
  },
  "input": {
    "prompt": "…",
    "variables": { },
    "attachments": [ { "path": "…", "sha256": "…" } ]
  },
  "input_hash": "sha256:…",
  "expected": {
    "output_signature": "sha256:…",
    "output_signature_schema": "normalized-v1",
    "tool_calls": [
      { "seq": 1, "tool": "read_file", "args_hash": "sha256:…" },
      { "seq": 2, "tool": "grep", "args_hash": "sha256:…" }
    ]
  },
  "stratum": { "task_type": "code_review", "weight": 0.14 }
}
```

**Output signature** is a hash over a *normalized* rendering of the final output: whitespace collapsed, timestamps/IDs/UUIDs/hex-blob addresses masked, numeric literals rounded to 3 significant digits, and list ordering preserved unless the tool is declared order-insensitive in `tests/golden/normalizers.yaml`.

**Tool-call sequence** records only `(seq, tool, args_hash)` — argument values are hashed so the golden set stays small and PII-free, while order and tool identity are still enforced.

A manifest is rewritten at `tests/golden/manifest.json` recording `n`, `strata`, `prompt_version`, and `config_hash` at freeze time.

---

## 2. `replay run [--filter task_type]`

Re-executes every golden case against the **current** prompt and config.

### Execution

- Cases run in parallel (`--jobs`, default = CPU count), each in a sandbox with network off and a fixed seed clock so normalizers see stable time.
- `--filter task_type` restricts execution to one or more strata (repeatable, comma-separated). Filtered runs still write a full `report.md`, but the manifest records `partial: true` and the strata actually exercised, so a partial run never silently clears a failed stratum.
- Model calls are recorded, not replayed from cache, unless `--offline` is passed (in which case cached responses are used and the report is marked `OFFLINE`).

### Diffing

For each case, three comparisons are made:

1. **Output signature** — exact match required.
2. **Tool-call sequence** — tool identity and order must match; extra or missing calls are `TOOL_SEQ` diffs.
3. **Task success** — a case that errors or times out is `RUNTIME_FAIL`.

Diff classes: `SIG_MISMATCH`, `TOOL_SEQ`, `TOOL_EXTRA`, `TOOL_MISSING`, `RUNTIME_FAIL`, `ERROR`.

### Report

Writes `tests/golden/report.md`:

```markdown
# Golden Replay Report
- generated: 2025-01-14T10:02:11Z
- prompt_version: v13   config_hash: sha256:…
- cases: 50  passed: 47  failed: 3  (filter: none)

## Failures
| id | task_type | diff | detail |
| --- | --- | --- | --- |
| 01JQZ8… | code_review | SIG_MISMATCH | signature drift, first diff at line 4 |
…

## Per-stratum
| task_type | n | pass | rate |
| --- | --- | --- | --- |
| code_review | 10 | 9 | 90% |
```

Exit code is `1` if any case fails, `0` otherwise. `--update` rewrites expected signatures in place (explicit opt-in, never used in CI).

---

## 3. CI integration

`replay run` is a **required check** on every PR to `main`:

```yaml
golden-replay:
  runs-on: ubuntu-latest
  needs: build
  steps:
    - uses: actions/checkout@v4
    - uses: actions/setup-python@v5
      with: { python-version: "3.12" }
    - run: pip install -e .
    - run: replay run --jobs 4
      env:
        REPLAY_MODEL_KEY: ${{ secrets.REPLAY_MODEL_KEY }}
    - uses: actions/upload-artifact@v4
      if: always()
      with:
        name: golden-report
        path: tests/golden/report.md
```

- Required-status, non-skippable; a red `golden-replay` blocks merge.
- The report is uploaded as an artifact on every run so failures are readable from the PR.
- Prompt or config changes must ship with either a passing `replay run` or an explicit `replay run --update` commit that updates signatures in the same PR (reviewable as a signature-only diff).

---

## 4. `replay promote --id <id>`

Adds a single captured task to the golden set without re-running a full snapshot.

```
replay promote --id 01JQZ9…            # promote by task run id
replay promote --id 01JQZ9… --task-type code_review
```

Behaviour:

1. Resolves the run id from the task log; fails if the task is not `success`.
2. Applies the same normalization and signature computation as `snapshot`.
3. Rejects duplicates by `input_hash` + `task_type` unless `--force`.
4. Writes `tests/golden/<task_type>/<id>.json`, updates `manifest.json` (`n` incremented, stratum weight recomputed), and prints the new case path.
5. Does **not** touch existing cases; promotion is additive only.

Promoted cases are indistinguishable from snapshot cases and are picked up by the next `replay run` automatically.