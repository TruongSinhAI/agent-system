```python
"""Throughput & Latency dashboard.

Adds a `Throughput & Latency` widget to the task dashboard, backed by
`GET /api/metrics/summary?window=7d`.

Widget panels:
  1. Hourly task-count sparkline (last 24h and last 7d).
  2. p50/p95/p99 duration histogram per task_type.
  3. 'Learned value' counter: knowledge entries added today + top-5
     most-reused episodes.

Response shape:
  {total, by_hour[], duration_percentiles{p50,p95,p99}, kb_added, top_episodes[]}
"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from flask import Blueprint, jsonify, request

metrics_bp = Blueprint("metrics", __name__, url_prefix="/api/metrics")

WINDOWS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
DEFAULT_WINDOW = "7d"
SPARKLINE_BUCKETS = 24
TOP_EPISODES = 5


# --------------------------------------------------------------------------
# data access (task log + knowledge base)
# --------------------------------------------------------------------------
def _task_log():
    """Injectable seam; swap for the real task-log store."""
    from app import task_log  # noqa: WPS433

    return task_log


def _knowledge_base():
    from app import knowledge_base  # noqa: WPS433

    return knowledge_base


def _utcnow():
    return datetime.now(timezone.utc)


def _as_utc(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# aggregation
# --------------------------------------------------------------------------
def _bucket_index(dt, start, span, buckets):
    elapsed = (_as_utc(dt) - start).total_seconds()
    if elapsed < 0:
        return None
    idx = int(elapsed / (span.total_seconds() / buckets))
    return idx if idx < buckets else None


def _percentile(sorted_values, q):
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def summarize(window=DEFAULT_WINDOW):
    span = WINDOWS.get(window, WINDOWS[DEFAULT_WINDOW])
    now = _utcnow()
    start = now - span

    total = 0
    by_hour = [0] * SPARKLINE_BUCKETS
    durations = defaultdict(list)
    kb_added = 0
    episode_reuse = Counter()

    for task in _task_log():
        ts = _as_utc(task["created_at"])
        if ts < start or ts > now:
            continue
        total += 1

        idx = _bucket_index(ts, now - timedelta(hours=SPARKLINE_BUCKETS),
                            timedelta(hours=SPARKLINE_BUCKETS), SPARKLINE_BUCKETS)
        if idx is not None:
            by_hour[idx] += 1

        dur = task.get("duration_ms")
        if dur is not None:
            durations[task.get("task_type", "unknown")].append(float(dur))

        for ep in task.get("episodes_used") or []:
            episode_reuse[ep] += 1

    for entry in _knowledge_base():
        if _as_utc(entry["created_at"]) >= now - timedelta(days=1):
            kb_added += 1

    all_durations = sorted(d for vals in durations.values() for d in vals)

    per_type = {
        tt: {
            "count": len(vals),
            "p50": _percentile(sorted(vals), 0.50),
            "p95": _percentile(sorted(vals), 0.95),
            "p99": _percentile(sorted(vals), 0.99),
        }
        for tt, vals in sorted(durations.items())
    }

    return {
        "window": window,
        "total": total,
        "by_hour": by_hour,
        "duration_percentiles": {
            "p50": _percentile(all_durations, 0.50),
            "p95": _percentile(all_durations, 0.95),
            "p99": _percentile(all_durations, 0.99),
        },
        "duration_by_type": per_type,
        "kb_added": kb_added,
        "top_episodes": [
            {"episode": ep, "reuses": n}
            for ep, n in episode_reuse.most_common(TOP_EPISODES)
        ],
    }


# --------------------------------------------------------------------------
# endpoint
# --------------------------------------------------------------------------
@metrics_bp.route("/summary", methods=["GET"])
def summary():
    window = request.args.get("window", DEFAULT_WINDOW)
    if window not in WINDOWS:
        return jsonify({"error": f"unknown window {window!r}",
                        "allowed": sorted(WINDOWS)}), 400
    return jsonify(summarize(window))


# --------------------------------------------------------------------------
# widget
# --------------------------------------------------------------------------
WIDGET_TEMPLATE = """
<section class="dashboard-widget" id="throughput-latency"
         data-window="{window}">
  <header>
    <h2>Throughput &amp; Latency</h2>
    <select data-role="window">
      <option value="24h">24h</option>
      <option value="7d" selected>7d</option>
      <option value="30d">30d</option>
    </select>
  </header>

  <div class="panel panel--sparkline">
    <h3>Task volume</h3>
    <svg data-role="sparkline-24h" role="img"
         aria-label="Hourly task counts, last 24 hours"></svg>
    <svg data-role="sparkline-7d" role="img"
         aria-label="Hourly task counts, last 7 days"></svg>
  </div>

  <div class="panel panel--histogram">
    <h3>Duration p50 / p95 / p99 by task_type</h3>
    <table data-role="histogram">
      <thead><tr><th>task_type</th><th>p50</th><th>p95</th><th>p99</th></tr></thead>
      <tbody></tbody>
    </table>
  </div>

  <div class="panel panel--learned-value">
    <h3>Learned value</h3>
    <p><span data-role="kb-added">0</span> knowledge entries added today</p>
    <ol data-role="top-episodes"></ol>
  </div>
</section>
"""

WIDGET_SCRIPT = """
async function renderThroughputLatency(window) {
  const res = await fetch(`/api/metrics/summary?window=${window}`);
  const m = await res.json();
  const root = document.getElementById('throughput-latency');

  root.querySelector('[data-role="sparkline-24h"]')
      .setAttribute('data-values', m.by_hour.slice(-24).join(','));
  root.querySelector('[data-role="sparkline-7d"]')
      .setAttribute('data-values', m.by_hour.join(','));

  const rows = Object.entries(m.duration_by_type).map(([tt, d]) =>
    `<tr><td>${tt}</td><td>${d.p50}</td><td>${d.p95}</td><td>${d.p99}</td></tr>`
  ).join('');
  root.querySelector('[data-role="histogram"] tbody').innerHTML = rows;

  root.querySelector('[data-role="kb-added"]').textContent = m.kb_added;
  root.querySelector('[data-role="top-episodes"]').innerHTML =
    m.top_episodes.map(e => `<li>${e.episode} &times;${