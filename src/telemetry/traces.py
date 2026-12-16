# Trace & Reporting Subsystem

## 1. Per-task trace records

Every task execution appends one JSON object per line to `traces/YYYY-MM-DD.jsonl`
(the file is chosen by the task's start date, in local time; the directory is
created on first write).

Record schema:

```json
{
  "task_id": "t-2024-0001",
  "timestamp": "2024-01-09T14:03:22.481Z",
  "plan_steps": [
    {"index": 0, "name": "ingest", "status": "ok"},
    {"index": 1, "name": "embed", "status": "ok"},
    {"index": 2, "name": "verify", "status": "retried"}
  ],
  "tool_calls": [
    {"seq": 0, "tool": "kb.search", "args": {"q": "trace schema", "k": 5},
     "latency_ms": 41, "ok": true},
    {"seq": 1, "tool": "kb.write", "args": {"path": "notes/x.md", "bytes": 1204},
     "latency_ms": 12, "ok": true}
  ],
  "latencies_ms": {"plan": 88, "tools": 53, "total": 141},
  "token_spend": {"prompt": 3120, "completion": 740, "total": 3860},
  "retry_count": 1,
  "output_hash": "sha256:9f2c1e7b4a..."
}
```

Fields are always present; unknown tool args are recorded verbatim, and
`output_hash` is the SHA-256 of the task's final serialized output.

## 2. `kb timeline --task <id>`

Replays a single task step by step from the trace store:

```
$ kb timeline --task t-2024-0001
t-2024-0001  2024-01-09T14:03:22Z  total 141ms  tokens 3860  retries 1
  0. ingest    ok
  1. embed     ok
  2. verify    retried (1x)
  tool 0  kb.search  q="trace schema" k=5            41ms  ok
  tool 1  kb.write   path=notes/x.md bytes=1204      12ms  ok
output sha256:9f2c1e7b4a...
```

Options: `--task <id>` (required), `--raw` (emit the JSON record unchanged),
`--from <date>` / `--to <date>` to widen the trace files searched. Task ids not
found in any trace file exit 1 with `no trace for <id>`.

## 3. `kb report --daily`

Prints the 249-task summary for the current day, including the new sub-metrics
declared in `metrics.yaml`:

```
$ kb report --daily
day 2024-01-09   tasks 249   ok 241   failed 8
latency      p50 118ms   p95 640ms   max 2100ms
tokens       total 912,400   avg/task 3,664
retries      37 total   tasks with >=1 retry 22
traces       traces/2024-01-09.jsonl (249 records, 4.1 MB)
```

The metric list and their aggregation rules are read from `metrics.yaml`; adding
a sub-metric there is sufficient for it to appear in the daily report without a
code change.