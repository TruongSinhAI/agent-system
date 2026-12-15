# review digest

Automated weekly self-review digest. Aggregates task telemetry, knowledge-base activity, and canary results into a single markdown (or JSON) report suitable for review, posting, or archival.

## Usage

```
review digest [--window 7d] [--format md|json] [--out <path>] [--webhook <url>]
```

### Options

| Flag | Default | Description |
|---|---|---|
| `--window <duration>` | `7d` | Reporting window. Accepts `d`/`w`/`h` suffixes (e.g. `7d`, `2w`, `24h`). Window is aligned to ISO week boundaries when set to `7d`. |
| `--format <md\|json>` | `md` | Output serialization. `md` writes a human-readable report; `json` writes a machine-readable payload with the same fields. |
| `--out <path>` | auto | Explicit output path. When omitted, writes to `reports/weekly/YYYY-WW.md` (or `.json` for `--format json`), where `YYYY-WW` is the ISO year and week number of the window's end date. |
| `--webhook <url>` | none | Optionally POST the rendered report (or JSON payload) to the given webhook after writing to disk. Retries 3x with exponential backoff; a webhook failure does not fail the command, it is reported as a warning. |
| `--no-write` | false | Skip writing the file; only render and (optionally) post. |
| `--dry-run` | false | Render to stdout and exit without writing or posting. |

## Output location

```
reports/weekly/YYYY-WW.md
reports/weekly/YYYY-WW.json
```

Parent directories are created as needed. Existing files for the same week are overwritten; use `--out` to retain history.

## Report sections

### 1. Task types by volume

Top 10 task types ranked by count within the window, with share of total volume.

| Task type | Count | Share | Δ vs prior window |
|---|---:|---:|---:|

### 2. Latency and cost per type

For each of the top 10 task types, report p50/p95 latency and total + mean cost.

| Task type | Count | p50 latency | p95 latency | Total cost | Mean cost |
|---|---:|---:|---:|---:|---:|

Latency is measured end-to-end from task submission to terminal state. Cost is the sum of recorded token, tool, and API charges.

### 3. Lowest-scoring tasks

The 5 tasks with the lowest quality score in the window, each annotated with its `failure_mode` label.

| Task id | Score | failure_mode | Task type | Note |
|---|---:|---|---|---|

Tasks with no recorded score are excluded. `failure_mode` values come from the classifier; unlabeled tasks are shown as `unlabeled`.

### 4. Knowledge base growth

Growth curve over the window (entries added, entries updated, net growth, per day), plus the top 5 most-retrieved entries.

```
entries_added:   [ ... ]   # per-day series
entries_updated: [ ... ]
net_growth:      [ ... ]
```

| Entry | Retrievals | Hit rate | Last retrieved |
|---|---:|---:|---|

### 5. Canary pass rate

Pass rate of the canary suite over the window, with the total run count and any failing checks.

```
canary_pass_rate: 98.2%   (56/57 runs)
failing_checks:   [ check_name, ... ]
```

### 6. Candidate automation opportunities

A generated list of 3 candidate automation opportunities, derived from task types that appear **more than 20 times per week** (normalized to the selected window) and exhibit **high `step_efficiency` variance**.

For each candidate:

```
1. <task_type>
   occurrences/window: 34
   step_efficiency:    mean 0.61, variance 0.048 (σ 0.219)
   rationale:          high volume with inconsistent step counts suggests
                       a repeatable multi-step procedure worth templating
   suggested_action:   extract a reusable plan for the common step sequence
```

Ranking is by `occurrences/window * step_efficiency_variance`, descending. If fewer than 3 task types meet the threshold, the section lists the closest candidates and notes that the threshold was not met.

## Webhook payload

For `--webhook`, the command POSTs JSON:

```json
{
  "week": "2025-W07",
  "window": "7d",
  "generated_at": "2025-02-17T00:00:00Z",
  "summary": {
    "task_types": 10,
    "total_tasks": 214,
    "canary_pass_rate": 0.982,
    "kb_net_growth": 12
  },
  "report_markdown": "...",
  "opportunities": [ ... ]
}
```

## Exit codes

| Code | Meaning |
|---:|---|
| 0 | Report generated successfully |
| 1 | No data available for the requested window |
| 2 | Invalid flag or unsupported format |
| 3 | Write failed (permissions, path) |

Webhook failures emit a warning and still exit 0 unless `--require-webhook` is passed.

## Examples

```
# Default: last 7 days, markdown, reports/weekly/2025-W07.md
review digest

# Fortnightly window, JSON output to a custom path
review digest --window 2w --format json --out reports/biweekly/2025-W06.json

# Render to stdout and post to a webhook, without writing a file
review digest --no-write --webhook https://hooks.example.com/review
```