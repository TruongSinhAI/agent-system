# Reflector Agent

## Overview

The Reflector is a post-batch evaluation agent. It runs after every batch of tasks completes, scores the batch's own output, and routes the result into the knowledge base.

## Trigger

- Fires once per batch, after all tasks in the batch have returned.
- Runs on a cheap model (not the primary task model) to keep cost negligible relative to the batch.

## Rubric

The Reflector scores its own output on three axes, each 1–5:

| Axis | 1 | 3 | 5 |
|---|---|---|---|
| **Correctness** | Output is wrong or contradicts the task | Output is usable but contains errors or unverified claims | Output is fully correct and verifiable |
| **Completeness** | Major parts of the task are missing | Some sub-requirements unaddressed | Every sub-requirement addressed |
| **Tool-choice efficiency** | Excessive or wasted tool calls | Some redundant calls | Minimal, well-justified tool calls |

An entry's overall score is the minimum of the three axes.

## Routing

- **Score <= 3** → append the entry to `knowledge/uncertainties.md` and queue it for human review.
- **Score = 5** → append the entry to the few-shot pool in `knowledge/exemplars.md`.

## Few-shot injection

Exemplars added to `knowledge/exemplars.md` are injected into the task prompt for the next **24 hours** from their write time, then expire and are dropped from the prompt (the file entry is retained for audit).