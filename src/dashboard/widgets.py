{
  "version": 2,
  "rows": [
    {
      "id": "reliability",
      "label": "Reliability",
      "order": 4,
      "widgets": [
        "knowledge.growth",
        "knowledge.growth.capture",
        "cost.latency",
        "unverified.successes",
        "task.patterns",
        "success.efficiency",
        "knowledge.coverage",
        "kb.top_reused",
        "success_rate.sparkline",
        "latency.percentiles",
        "near_miss.trend",
        "kb.growth",
        "throughput.trend",
        "pattern.reuse",
        "soft_success.rate",
        "success.quality",
        "uncovered.task_types",
        "throughput.latency",
        "cost.per_task"
      ]
    },
    {
      "id": "learning",
      "label": "Learning",
      "order": 5,
      "widgets": [
        "throughput.trend",
        "knowledge.growth.weekly",
        "cost.latency.p95",
        "playbook.coverage"
      ]
    }
  ],
  "widgets": {
    "knowledge.growth": {
      "id": "knowledge.growth",
      "title": "Knowledge Growth",
      "type": "sparkline+stat",
      "row": "reliability",
      "size": { "w": 4, "h": 2 },
      "series": [
        {
          "id": "kb_entries",
          "kind": "sparkline",
          "metric": "kb.entry_count",
          "window": "30d",
          "granularity": "1d",
          "source": "knowledge_base.entries",
          "aggregate": "count",
          "color": "#4C8BF5"
        }
      ],
      "stats": [
        {
          "id": "coverage_pct",
          "label": "Coverage",
          "kind": "percent",
          "formula": "tasks_with_kb_template / tasks_total",
          "numerator": {
            "source": "tasks",
            "filter": "kb_template_id != null",
            "window": "today"
          },
          "denominator": {
            "source": "tasks",
            "window": "today"
          },
          "format": "0.0%",
          "thresholds": { "warn": 0.6, "critical": 0.4 }
        },
        {
          "id": "coverage_by_task_type",
          "label": "Coverage by Task Type",
          "kind": "percent",
          "formula": "tasks_with_kb_template / tasks_total",
          "group_by": "task_type",
          "numerator": {
            "source": "tasks",
            "filter": "kb_template_id != null",
            "window": "30d"
          },
          "denominator": {
            "source": "tasks",
            "window": "30d"
          },
          "format": "0.0%",
          "sort": "asc",
          "limit": 10,
          "thresholds": { "warn": 0.6, "critical": 0.4 }
        }
      ],
      "empty_state": "No KB entries recorded in the last 30 days."
    },
    "knowledge.growth.capture": {
      "id": "knowledge.growth.capture