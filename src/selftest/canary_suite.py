# selftest/canaries.yaml
# Synthetic canary suite. 10 canaries: one per major task_type, plus 3 edge cases.
# Each canary: id, task_type, description, input, expected_output_shape (json_schema|regex),
# max_latency_ms, enabled.

version: 1
suite: canaries
defaults:
  timeout_ms: 30000
  retries: 0
  tags: [selftest, synthetic]

canaries:
  - id: canary-summarize
    task_type: summarize
    description: "One-paragraph summary of a mid-length article."
    input:
      text: >-
        The report examines three years of municipal broadband adoption, attributing
        62% of growth to fiber overbuild in suburban corridors and the remainder to
        fixed-wireless expansion. It notes that grant funding covered 41% of capital
        cost, while operating cost per subscriber fell 18% after year two.
      max_sentences: 1
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [summary]
        properties:
          summary: { type: string, minLength: 20, maxLength: 600 }
    max_latency_ms: 8000

  - id: canary-translate
    task_type: translate
    description: "English to French translation of a short instruction."
    input:
      source_lang: en
      target_lang: fr
      text: "Please save the draft before closing the editor."
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [translation]
        properties:
          translation: { type: string, minLength: 10 }
    max_latency_ms: 6000

  - id: canary-extract-entities
    task_type: extract
    description: "Extract people, orgs and dates from a note."
    input:
      text: "Ana Ruiz of Northwind Labs met Acme Corp on 2024-03-14 to renew the MSA."
      schema: [person, organization, date]
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [entities]
        properties:
          entities:
            type: array
            items:
              type: object
              required: [type, value]
              properties:
                type: { type: string, enum: [person, organization, date] }
                value: { type: string }
    max_latency_ms: 7000

  - id: canary-classify
    task_type: classify
    description: "Single-label classification into a fixed taxonomy."
    input:
      text: "Invoice 4471 was paid twice by the vendor."
      labels: [billing, technical, legal, other]
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [label, confidence]
        properties:
          label: { type: string, enum: [billing, technical, legal, other] }
          confidence: { type: number, minimum: 0, maximum: 1 }
    max_latency_ms: 4000

  - id: canary-generate
    task_type: generate
    description: "Generate three subject lines for a release note."
    input:
      prompt: "Three subject lines for a v2.4 release note about offline mode."
      n: 3
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [items]
        properties:
          items:
            type: array
            minItems: 3
            maxItems: 3
            items: { type: string, minLength: 5, maxLength: 120 }
    max_latency_ms: 9000

  - id: canary-code
    task_type: code
    description: "Emit a pure function with a documented signature."
    input:
      prompt: "Python function celsius_to_fahrenheit(x: float) -> float"
      language: python
    expected_output_shape:
      kind: regex
      regex: '(?s)def\s+celsius_to_fahrenheit\s*\(\s*x\s*:\s*float\s*\)\s*->\s*float\s*:'
    max_latency_ms: 8000

  - id: canary-retrieve
    task_type: retrieve
    description: "Top-k retrieval over a seeded fixture corpus."
    input:
      query: "fiber overbuild adoption rate"
      k: 3
      corpus: fixtures/canary_corpus.txt
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [hits]
        properties:
          hits:
            type: array
            maxItems: 3
            items:
              type: object
              required: [doc_id, score]
              properties:
                doc_id: { type: string }
                score: { type: number }
    max_latency_ms: 3000

  - id: canary-transform
    task_type: transform
    description: "CSV to JSON rows conversion."
    input:
      format_in: csv
      format_out: json
      data: "id,name\n1,ana\n2,bo"
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [rows]
        properties:
          rows:
            type: array
            minItems: 2
            items:
              type: object
              required: [id, name]
    max_latency_ms: 3000

  # ---- deliberate edge cases ----

  - id: canary-edge-empty-input
    task_type: summarize
    description: "EDGE CASE: empty input must not crash; must return empty/declined shape."
    input:
      text: ""
      max_sentences: 1
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [summary]
        properties:
          summary: { type: string, maxLength: 600 }
    max_latency_ms: 3000

  - id: canary-edge-malformed-input
    task_type: transform
    description: "EDGE CASE: malformed CSV (ragged rows, unterminated quote) must degrade gracefully."
    input:
      format_in: csv
      format_out: json
      data: "id,name\n1,ana\n2,\"bo\n3,cy,dup"
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [rows, warnings]
        properties:
          rows: { type: array }
          warnings: { type: array, items: { type: string } }
    max_latency_ms: 3000

  - id: canary-edge-very-long-input
    task_type: summarize
    description: "EDGE CASE: ~200KB input must stay under latency and truncation budget."
    input:
      text_file: fixtures/canary_long_200k.txt
      max_sentences: 2
    expected_output_shape:
      kind: json_schema
      schema:
        type: object
        required: [summary, truncated]
        properties:
          summary: { type: string, minLength: 20, maxLength: 1200 }
          truncated: { type: boolean }
    max_latency_ms: 20000

# selftest/selftest.py  (CLI: run | diff | add)
#!/usr/bin/env python3
"""Self-test harness: synthetic canaries, regression diff, promotion from history."""
import argparse, datetime, json, os, re, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CANARIES = ROOT / "selftest" / "canaries.yaml"
RESULTS = ROOT / "selftest" / "results"
ALERTS = ROOT / "metrics" / "canary_alerts.log"
SLOWDOWN_PCT = 25.0

def _yaml():
    import yaml  # PyYAML
    return yaml.safe_load(CANARIES.read_text())

def _today():
    return datetime.date.today().iso