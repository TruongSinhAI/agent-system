# DailyDigest Agent

## Schedule

- **Cron:** `0 6 * * *` (daily at 06:00, local time)
- **Time window:** previous calendar day, `00:00:00`–`23:59:59` inclusive
- **Idempotency:** re-running on the same day overwrites the same report file

## Inputs

| Source | Fields used |
|---|---|
| Task log | `task_id`, `signature`, `started_at`, `duration_ms`, `confidence`, `status`, `task_type` |
| Knowledge store | `key`, `promoted_at`, `last_used_at`, `use_count`, `status` |
| Dashboard | append-only log at `dashboard.md` |

## Outputs

1. **Report file:** `reports/digest-YYYY-MM-DD.md` (date = the day being reported on, not the run date)
2. **Dashboard line:** one line appended to `dashboard.md`

## Report Template

```markdown
# Daily Digest — YYYY-MM-DD

## Task Volume & Duration
- Tasks executed: N
- p50: Xs | p90: Ys | p95: Zs | p99: Ws
- Mean: A s | Max: B s

## Low-Confidence & Soft-Success Tasks
| Task ID | Signature | Confidence | Status | Duration |
|---|---|---|---|---|
| ... | `sig(...)` | 0.42 | soft_success | 12s |

## Knowledge Changes
### Newly Promoted
- `key` — promoted from tier X to tier Y (use_count: N)

### Newly Stale
- `key` — unused for N days (last_used: YYYY-MM-DD)

## Suggested Actions
Top 3 least-reused task types:

1. `task_type` — N uses in 30 days. **Recommendation:** consolidate into a pattern.
2. `task_type` — N uses in 30 days. **Recommendation:** retire.
3. `task_type` — N uses in 30 days. **Recommendation:** consolidate into a pattern.
```

## Selection Rules

- **Low-confidence:** `confidence < 0.60`
- **Soft-success:** `status == "soft_success"`
- **Newly promoted:** `promoted_at` within the reported day
- **Newly stale:** `last_used_at` older than 30 days and not already listed as stale on the prior day
- **Least-reused task types:** ranked ascending by `use_count` over a trailing 30-day window; ties broken by shortest total duration
- **Recommendation heuristic:** `use_count >= 3` → consolidate into a pattern; `use_count < 3` → retire

## Dashboard Line Format

```
YYYY-MM-DD | tasks=N | p90=Ys | lowconf=L | soft=S | promoted=P | stale=K | top-untouched: type1,type2,type3
```