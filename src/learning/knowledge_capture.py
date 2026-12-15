# Post-Task Capture Hook

Runs after every successful task and writes a structured entry to the knowledge base, converting the currently-empty 0-entry knowledge base into a compounding asset while the system is healthy.

## Entry schema

```json
{
  "task_signature": "<normalized intent hash>",
  "tool_sequence": ["<tool>", "..."],
  "params_that_worked": { "<param>": "<value>" },
  "duration_ms": 0,
  "token_cost": 0,
  "retry_count": 0,
  "timestamp": "<ISO-8601 UTC>"
}
```

## Behavior

1. **Trigger.** Fires only on task success. Failed, aborted, and cancelled tasks are not captured.
2. **Signature.** `task_signature = sha256(normalize(intent))`, where `normalize` lowercases, strips punctuation, collapses whitespace, and removes variable tokens (ids, timestamps, paths, quoted literals).
3. **Deduplication.** Keyed by `task_signature`. On collision, keep the highest-scoring variant; discard the loser.
4. **Scoring.** `score = 0.4 * success_confidence + 0.3 * (1 / (1 + retry_count)) + 0.2 * normalized_token_efficiency + 0.1 * normalized_latency_score`. Higher score wins; ties break on the later `timestamp`.
5. **Batch flush.** Entries accumulate in an in-memory buffer and flush to the knowledge base when either condition is met:
   - buffer reaches **25 entries**, or
   - **5 minutes** have elapsed since the first unflushed entry.
   Flush is a single append/write, avoiding per-task I/O overhead.
6. **Flush on shutdown.** A best-effort flush runs at process exit so buffered entries are not lost.
7. **Failure isolation.** Hook errors are caught, logged, and never propagate to the task result. A failed flush leaves the buffer intact for retry on the next trigger.

## Reference implementation

```python
import hashlib, re, time, threading

BATCH_SIZE = 25
FLUSH_INTERVAL_S = 300  # 5 minutes

_buffer = []
_lock = threading.Lock()
_last_flush = time.time()
_index = {}  # task_signature -> entry


def normalize_intent(intent: str) -> str:
    s = intent.lower()
    s = re.sub(r'"[^"]*"|\d{4}-\d{2}-\d{2}[^\s]*|[0-9a-f]{8,}|/[\w./-]+', ' ', s)
    return re.sub(r'\s+', ' ', re.sub(r'[^\w\s]', '', s)).strip()


def score(entry) -> float:
    eff = 1.0 / (1.0 + entry["token_cost"] / 1000.0)
    lat = 1.0 / (1.0 + entry["duration_ms"] / 1000.0)
    return (0.4 * entry.get("success_confidence", 1.0)
            + 0.3 / (1.0 + entry["retry_count"])
            + 0.2 * eff
            + 0.1 * lat)


def capture(task) -> None:
    global _last_flush
    entry = {
        "task_signature": hashlib.sha256(
            normalize_intent(task.intent).encode()).hexdigest()[:16],
        "tool_sequence": task.tools_used,
        "params_that_worked": task.params_that_worked,
        "duration_ms": task.duration_ms,
        "token_cost": task.token_cost,
        "retry_count": task.retry_count,
        "timestamp": task.finished_at.isoformat(),
    }
    with _lock:
        prev = _index.get(entry["task_signature"])
        if prev is None or score(entry) > score(prev):
            _index[entry["task_signature"]] = entry
            _buffer.append(entry)
        if len(_buffer) >= BATCH_SIZE or (time.time() - _last_flush) >= FLUSH_INTERVAL_S:
            flush()


def flush() -> None:
    global _last_flush
    if not _buffer:
        return
    batch, _buffer[:] = _buffer[:], []
    knowledge_base.append_batch(batch)
    _last_flush = time.time()
```