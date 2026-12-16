# Daily Report Digest

## Command

```bash
python -m src.cli report --daily
```

Renders a single terminal/Markdown digest and writes it to `reports/daily/YYYY-MM-DD.md`.

## Digest contents

- **Task count and success rate** — total tasks run in the last 24h, completed vs. failed, success percentage.
- **degradation_rate** — fraction of tasks whose output quality/regression check degraded.
- **Latency p50 / p95 / p99** — task end-to-end latency percentiles.
- **Token cost and estimated spend** — prompt + completion tokens, and USD estimate at current model pricing.
- **Top 5 task_signatures by volume** — signature, count, share of total.
- **Knowledge base size and delta since yesterday** — total entries, plus `+N/-M` change.
- **Distilled rules added** — count of new rules written to the rule store in the period.

## Output

- Markdown digest: `reports/daily/YYYY-MM-DD.md`
- Trend row appended to `reports/trend.csv`:

```csv
date,task_count,success_rate,degradation_rate,latency_p50,latency_p95,latency_p99,tokens,cost_usd,kb_size,kb_delta,rules_added
```

One line per run, oldest first.

## Scheduling

Cron job (02:15 daily, UTC):

```cron
15 2 * * * cd /app && /usr/bin/env python -m src.cli report --daily >> reports/daily/cron.log 2>&1
```

Install with:

```bash
(crontab -l 2>/dev/null; echo '15 2 * * * cd /app && /usr/bin/env python -m src.cli report --daily >> reports/daily/cron.log 2>&1') | crontab -
```