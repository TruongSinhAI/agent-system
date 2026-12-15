## `report daily`

Generates a markdown brief summarizing the previous day of agent activity and writes it to `reports/YYYY-MM-DD.md`, then appends a one-line summary to `reports/history.log` for trend tracking.

### Usage

```
report daily [--date YYYY-MM-DD] [--out reports/] [--no-log] [--json]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--date` | yesterday (local time) | Reporting day; window is `[date 00:00, date+1 00:00)` |
| `--out` | `reports/` | Output directory; created if missing |
| `--no-log` | off | Skip appending to `reports/history.log` |
| `--json` | off | Emit the same metrics as JSON to stdout instead of markdown |

Exit codes: `0` success, `1` no data for the window, `2` write failure.

### Report contents

1. **Task volume and 7-day trend** — total tasks for the reporting day, plus a sparkline-style table of the last 7 days (day, count, delta vs. prior day).
2. **Latency** — p50 and p95 end-to-end task latency, with mean and max as context.
3. **Token cost** — total tokens consumed (input + output + cached), split by model, and estimated USD cost.
4. **Top 5 task types by volume** — task type, count, share of total, median latency.
5. **KB growth** — entries added, entries updated, entries archived, and the top promoted playbooks (by promotion count and by downstream use).
6. **What changed** — diff versus the previous day's report: new/removed task types, latency shifts beyond ±10%, cost shifts beyond ±10%, and KB entries promoted or retired since yesterday.

### Output

`reports/YYYY-MM-DD.md`:

```markdown
# Daily Brief — 2025-03-14

## Volume
Tasks: 412 (+8.4% vs. 2025-03-13)
7-day: 380 401 397 428 391 380 412  ▁▂▂▃▂▁▃

## Latency
p50 1.9s   p95 7.4s   (mean 2.6s, max 31.2s)

## Cost
Tokens: 18.4M in / 3.1M out / 9.2M cached — est. $27.40

## Top task types
1. summarize_doc      118  28.6%  p50 1.4s
2. extract_fields      94  22.8%  p50 2.1s
3. classify            71  17.2%  p50 0.8s
4. rewrite             55  13.3%  p50 3.0s
5. translate           33   8.0%  p50 2.7s

## KB growth
Added 23 · Updated 11 · Archived 2
Promoted playbooks: retry_with_backoff (7), schema_guard (4), pdf_ocr_fallback (3)

## What changed
- New task type: translate (33 tasks)
- p95 latency +14.2% (6.5s → 7.4s)
- Cost -3.1%
- Promoted: retry_with_backoff, schema_guard
- Retired: legacy_html_parse
```

### History log

One line appended per run to `reports/history.log`, space-separated `key=value` so it stays grep- and awk-friendly:

```
date=2025-03-14 tasks=412 p50_ms=1900 p95_ms=7400 tokens_in=18400000 tokens_out=3100000 cost_usd=27.40 kb_added=23 kb_promoted=2 report=reports/2025-03-14.md
```

Lines are never rewritten in place; rerunning with `--date` appends a fresh line and the reader is expected to take the last entry per date.