# VariantAgent

## Purpose

Runs offline to explore alternate prompt formulations for the highest-volume task classes and promote a better one when it is strictly better on cost or latency without costing success.

## Scope

- Input: the weekly task ledger.
- Selection: the 20 task classes with the highest weekly volume.
- Cadence: offline, after the weekly ledger is finalized. No online traffic is touched.

## Procedure

1. For each of the 20 selected classes, generate 2 alternate prompts:
   - **Variant A — constrained:** shorter, tighter instructions; fewer tokens, narrower output contract.
   - **Variant B — decomposed:** explicit step-by-step decomposition of the task into ordered substeps.
2. For each variant, execute 10 replayed tasks drawn from a recorded fixture set for that class. Fixtures are replayed deterministically so variant and incumbent see identical inputs.
3. Record latency, token usage, and success-rate deltas for each variant against the incumbent prompt.
4. Write results to `experiments/variant_<class>.json`.

## Promotion rule

A variant becomes the new default for its class only when it beats the incumbent on **tokens** or **p95 latency** with **no success-rate regression**. If neither condition holds, or if success regresses, the incumbent stays.

## Write-back

The winning variant id is written back to `config/rules.yaml` for the affected class. Classes with no qualifying variant are left unchanged.

## Outputs

- `experiments/variant_<class>.json` — per-class variant results and deltas.
- `config/rules.yaml` — updated default variant id for classes where a variant was promoted.