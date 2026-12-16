# Learning Signal — Dashboard Widget

**Widget id:** `learning_signal`
**Title:** Learning Signal
**Placement:** Operator dashboard, row 1, column span 8
**Refresh:** 60s (live panels 1–3), 15s (panel 4)
**Data sources:** `kb_entries`, `tasks`, `playbooks`, `task_executions`, `kb_reuse_events`

---

## Layout

Four panels in a 2×2 grid. Panel 4 spans full width when degraded-task count > 0.

```
┌─────────────────────────┬─────────────────────────┐
│ 1. KB Growth           │ 2. KB Reuse Rate        │
│    sparkline, 30d      │    gauge + 7d trend     │
├─────────────────────────┼─────────────────────────┤
│ 3. Top 10 Reuse        │ 4. Degraded Tasks       │
│    Playbooks           │    (soft-failure rules) │
└─────────────────────────┴─────────────────────────┘
```

---

## Panel 1 — KB Growth Sparkline

- **Metric:** `kb_entries` created per day, last 30 days.
- **Chart:** sparkline, no axes, min/max labels, 30 points.
- **Overlay:** 7-day moving average as a faint line.
- **Empty state:** "No KB entries in the last 30 days."

```sql
SELECT date_trunc('day', created_at) AS d, count(*) AS entries
FROM kb_entries
WHERE created_at >= now() - interval '30 days'
GROUP BY 1 ORDER BY 1;
```

---

## Panel 2 — KB Reuse Rate

- **Definition:** `reuse_rate = tasks_with_kb_used / total_tasks` over the selected window (default 7d).
- `tasks_with_kb_used` = distinct `task_id` in `kb_reuse_events` where `retrieved = true` and `used_in_output = true`.
- **Display:** large percentage, delta vs. previous equal-length window, and a 14-day line chart underneath.
- **Guard:** if `total_tasks = 0`, render "No tasks in window" and suppress the alert below.

```sql
WITH t AS (
  SELECT count(DISTINCT id) AS total_tasks FROM tasks
  WHERE created_at >= now() - interval '7 days'
), u AS (
  SELECT count(DISTINCT task_id) AS used
  FROM kb_reuse_events
  WHERE retrieved AND used_in_output
    AND created_at >= now() - interval '7 days'
)
SELECT round(100.0 * u.used / nullif(t.total_tasks,0), 1) AS reuse_rate,
       t.total_tasks, u.used
FROM t, u;
```

---

## Panel 3 — Top 10 Highest-Reuse Playbooks

- **Sort:** `reuse_count` desc, tiebreak `confidence` desc, then `last_verified_at` desc.
- **Columns:** playbook name, reuse count, `confidence` (0–100%), `last_verified_at` (relative, e.g. "3d ago").
- **Staleness flag:** amber dot when `last_verified_at` is older than 30 days or `confidence < 60`.
- **Limit:** 10 rows.

```sql
SELECT p.id, p.name, count(r.id) AS reuse_count,
       p.confidence, p.last_verified_at
FROM playbooks p
LEFT JOIN kb_reuse_events r ON r.playbook_id = p.id AND r.used_in_output
GROUP BY p.id, p.name, p.confidence, p.last_verified_at
ORDER BY reuse_count DESC, p.confidence DESC, p.last_verified_at DESC
LIMIT 10;
```

---

## Panel 4 — Degraded Tasks

Tasks flagged by the soft-failure rules. Each row links to the task trace.

- **Rules:**
  - `retrieved_but_unused` — KB hit recorded, no citation in output.
  - `low_confidence_playbook` — matched playbook `confidence < 60`.
  - `stale_playbook` — matched playbook `last_verified_at` older than 30 days.
  - `partial_completion` — task ended `degraded` rather than `ok` or `failed`.
  - `empty_retrieval` — retrieval returned 0 chunks for a task that required KB context.
- **Columns:** task id, rule, age, playbook, confidence.
- **Empty state:** "No degraded tasks."

```sql
SELECT t.id, f.rule, t.created_at, p.name AS playbook, p.confidence
FROM tasks t
JOIN task_soft_failures f ON f.task_id = t.id
LEFT JOIN playbooks p ON p.id = t.playbook_id
WHERE t.created_at >= now() - interval '7 days'
ORDER BY t.created_at DESC;
```

---

## Alert — KB Not Being Retrieved

Fires when the KB is populated but retrieval is not landing.

- **Condition:** `kb_entries` count > 0 **and** `first_kb_entry_at` is at least 7 days old **and** `total_tasks >= 5` **and** `reuse_rate < 20`.
- **Message:** `KB not being retrieved — check executor wiring`
- **Severity:** warning. **Channel:** dashboard banner + operator notification.
- **Dedupe:** once per 24h while the condition holds; clears automatically when `reuse_rate >= 20`.
- **Suggested first checks:** executor KB-client enabled flag, retrieval timeout, embedding index freshness, `kb_reuse_events` writer.

```sql
SELECT (count(*) > 0) AS kb_non_empty,
       min(created_at) AS first_kb_entry_at
FROM kb_entries;
-- alert when: kb_non_empty AND first_kb_entry_at < now() - interval '7 days'
--            AND total_tasks >= 5 AND reuse_rate < 20
```