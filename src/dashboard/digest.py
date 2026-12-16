# Digest Generator

## Overview

Adds a `digest` command that compiles a daily operational digest and delivers it to a configured channel.

## Command: `digest run`

```
digest run --date today
```

| Flag | Description |
|---|---|
| `--date <today\|YYYY-MM-DD>` | Reporting date. Defaults to `today`. |
| `--out <path>` | Override output path. Default `reports/digest-<date>.md`. |
| `--dry-run` | Print to stdout, write nothing. |

Output file: `reports/digest-<date>.md` (created if missing; overwritten on re-run for the same date).

### Report sections

The generated markdown contains exactly five sections, in this order:

1. **Volume & Quality** — task count and quality index for the date, each expressed against the trailing 7-day mean (absolute value, delta, and percent change).
2. **Top 5 Recurring Task Signatures** — signature, occurrence count, and a `promote to KB?` flag (`yes`/`no`) set when occurrences exceed the promotion threshold.
3. **Pending KB Candidates** — sorted by score descending, each with a one-line summary.
4. **Latency & Cost Outliers** — p95 latency and cost outliers, each listing the offending task IDs.
5. **Recommended Action for Tomorrow** — a single recommended action.

### Example output

```markdown
# Daily Digest — 2026-02-11

## 1. Volume & Quality
- Tasks: 412 (7-day mean 388, +6.2%)
- Quality index: 0.81 (7-day mean 0.84, -0.03)

## 2. Top 5 Recurring Task Signatures
| # | Signature | Count | Promote to KB? |
|---|-----------|-------|----------------|
| 1 | `retry:stripe-webhook-429` | 38 | yes |
| 2 | `parse:pdf-invoice-scan` | 21 | yes |
| 3 | `fetch:s3-list-prefix` | 17 | no |
| 4 | `notify:slack-rate-limit` | 12 | no |
| 5 | `validate:schema-v3` | 9 | no |

## 3. Pending KB Candidates
- 0.92 — Stripe webhook 429 backoff: retry with jitter, cap 5.
- 0.87 — Scanned invoice PDFs need OCR pre-pass before parse.
- 0.64 — S3 list pagination drops at >1k keys.

## 4. Latency & Cost Outliers
- p95 latency: 4.8s (threshold 3.0s) — tasks: t_8812, t_8840, t_8903
- Cost outliers: t_8871 ($2.40), t_8899 ($1.95)

## 5. Recommended Action for Tomorrow
Promote `retry:stripe-webhook-429` to the KB and wire it into the webhook handler.
```

## Command: `digest send`

```
digest send --channel <slack|email> [--date today] [--file <path>]
```

| Flag | Description |
|---|---|
| `--channel slack\|email` | Delivery target. Required. |
| `--date <date>` | Which digest to send. Defaults to `today`. |
| `--file <path>` | Send an explicit file instead of the dated digest. |

Sends the contents of `reports/digest-<date>.md`. Exits non-zero if the file is missing, prompting `digest run` first.

## Scheduling

Registered as a scheduled job that runs after the daily close-out:

```cron
# Daily digest at 23:45 local
45 23 * * *  digest run --date today && digest send --channel slack
```

Equivalent scheduled-job definition:

```yaml
schedule: "45 23 * * *"
job: digest
command: digest run --date today && digest send --channel slack
timeout: 300
retry: 2
```