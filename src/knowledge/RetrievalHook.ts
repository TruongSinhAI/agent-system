```ts
// kb/retrieval_hook.ts
//
// Pre-task retrieval hook.
//
// Runs before every task is dispatched: queries the knowledge base with the
// task description, injects the matches into the system prompt under a
// `## Relevant prior knowledge` block, and logs every hit/miss to
// data/kb/retrieval_log.jsonl so retrieval precision can be measured.

import { promises as fs } from "fs";
import * as path from "path";

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------

export interface KbRetrievalConfig {
  /** Master switch for the pre-task retrieval hook. Default: true. */
  enabled: boolean;
  /** Hard cap on tokens injected into the prompt. Default: 400. */
  max_tokens: number;
  /** Number of candidates requested from the knowledge base. Default: 3. */
  topK: number;
  /** Minimum confidence for a match to be considered a hit. Default: 0.6. */
  minConfidence: number;
  /** Where hit/miss records are appended. Default: data/kb/retrieval_log.jsonl */
  log_path: string;
}

export const DEFAULT_KB_RETRIEVAL_CONFIG: KbRetrievalConfig = {
  enabled: true,
  max_tokens: 400,
  topK: 3,
  minConfidence: 0.6,
  log_path: "data/kb/retrieval_log.jsonl",
};

/**
 * Merge user config over defaults. Unknown keys are ignored; `enabled` and
 * `max_tokens` are the two flags called out by the spec and are always
 * resolved to a concrete value.
 */
export function resolveKbRetrievalConfig(
  overrides?: Partial<KbRetrievalConfig>,
): KbRetrievalConfig {
  const cfg: KbRetrievalConfig = { ...DEFAULT_KB_RETRIEVAL_CONFIG, ...overrides };
  cfg.enabled = cfg.enabled !== false;
  cfg.max_tokens = Number.isFinite(cfg.max_tokens) ? cfg.max_tokens : 400;
  cfg.topK = cfg.topK > 0 ? cfg.topK : 3;
  cfg.minConfidence = cfg.minConfidence >= 0 ? cfg.minConfidence : 0.6;
  return cfg;
}

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type TaskType =
  | "code"
  | "docs"
  | "test"
  | "refactor"
  | "review"
  | "research"
  | "other";

export interface Task {
  id: string;
  description: string;
  task_type: TaskType;
}

export interface KbMatch {
  id: string;
  text: string;
  confidence: number;
  source?: string;
}

export interface Kb {
  retrieve(args: {
    query: string;
    task_type: TaskType;
    topK: number;
    minConfidence: number;
  }): Promise<KbMatch[]>;
}

export interface RetrievalLogRecord {
  ts: string;
  task_id: string;
  task_type: TaskType;
  query: string;
  enabled: boolean;
  hit: boolean;
  hits: number;
  candidates: number;
  injected_tokens: number;
  max_tokens: number;
  top_confidence: number | null;
  match_ids: string[];
  error?: string;
}

// ---------------------------------------------------------------------------
// Token budgeting
// ---------------------------------------------------------------------------

/** Cheap approximation: ~4 chars per token. Good enough for prompt budgeting. */
export function estimateTokens(text: string): number {
  return Math.ceil(text.length / 4);
}

/**
 * Fill the token budget greedily, highest-confidence first, never splitting a
 * single match across the boundary. Returns the kept matches plus the tokens
 * they account for.
 */
export function fitToBudget(
  matches: KbMatch[],
  maxTokens: number,
): { kept: KbMatch[]; tokens: number } {
  const kept: KbMatch[] = [];
  let tokens = 0;
  for (const m of matches) {
    const t = estimateTokens(m.text);
    if (tokens + t > maxTokens) continue; // skip, keep trying smaller ones
    kept.push(m);
    tokens += t;
  }
  return { kept, tokens };
}

// ---------------------------------------------------------------------------
// Prompt injection
// ---------------------------------------------------------------------------

export const RELEVANT_KNOWLEDGE_HEADER = "## Relevant prior knowledge";

/**
 * Append the `## Relevant prior knowledge` block to the system prompt.
 * Returns the prompt unchanged when there is nothing to inject.
 */
export function injectRelevantKnowledge(
  systemPrompt: string,
  matches: KbMatch[],
): string {
  if (matches.length === 0) return systemPrompt;

  const body = matches
    .map((m) => {
      const src = m.source ? ` (${m.source})` : "";
      return `- [${m.id}]${src} (conf ${m.confidence.toFixed(2)}): ${m.text}`;
    })
    .join("\n");

  const block = `\n\n${RELEVANT_KNOWLEDGE_HEADER}\n${body}\n`;
  return systemPrompt.length > 0 ? `${systemPrompt}${block}` : block.trimStart();
}

// ---------------------------------------------------------------------------
// Logging
// ---------------------------------------------------------------------------

let logQueue: Promise<void> = Promise.resolve();

/** Append one JSON line to the retrieval log. Never throws into the caller. */
export function logRetrieval(record: RetrievalLogRecord): void {
  const line = JSON.stringify(record) + "\n";
  logQueue = logQueue
    .then(async () => {
      const dir = path.dirname(record.log_path ?? DEFAULT_KB_RETRIEVAL_CONFIG.log_path);
      await fs.mkdir(dir, { recursive: true });
      await fs.appendFile(record.log_path, line, "utf8");
    })
    .catch(() => {
      /* logging must never break task dispatch */
    });
}

// ---------------------------------------------------------------------------
// The hook
// ---------------------------------------------------------------------------

export interface RetrievalHookResult {
  system_prompt: string;
  hit: boolean;
  hits: number;
  injected_tokens: number;
}

/**
 * Pre-task retrieval hook.
 *
 *   const ctx = await kb.retrieve({
 *     query: task.description,
 *     task_type,
 *     topK: 3,
 *     minConfidence: 0.6,
 *   })
 *
 * Matches are injected into the system prompt under
 * `## Relevant prior knowledge`, bounded by `kb.retrieval.max_tokens`, and
 * every hit/miss is logged to data/kb/retrieval_log.jsonl.
 */
export async function preTaskRetrievalHook(args: {
  kb: Kb;
  task: Task;
  systemPrompt: string;
  config?: Partial<KbRetrievalConfig>;
}): Promise<RetrievalHookResult> {
  const cfg = resolveKbRetrievalConfig(args.config);
  const { kb, task, systemPrompt } = args;

  const base: Omit<RetrievalLogRecord, "hit" | "hits" | "injected_tokens" | "top_confidence" | "match_ids"> = {
    ts: new Date().toISOString(),
    task_id: task.id,
    task_type: task.task_type,
    query: task.description,
    enabled: cfg.enabled,
    candidates: 0,
    max_tokens: cfg.max_tokens,
    log_path: cfg.log_path,
  };

  // Flag off: skip retrieval entirely, still record the miss for the baseline.
  if (!cfg.enabled) {
    logRetrieval({ ...base, hit: false, hits: 0, injected_tokens: 0, top_confidence: null, match_ids: [] });
    return { system_prompt: systemPrompt, hit: false, hits: 0, injected_tokens: 0 };
  }

  let matches: KbMatch[] = [];
  let error: string | undefined;

  try {
    matches = await kb.retrieve({
      query: task.description,
      task_type: task.task_type,
      topK: cfg.topK,
      minConfidence: cfg.minConfidence,
    });
  } catch (e) {
    error = e instanceof Error ? e.message : String(e);
    matches = [];
  }

  const { kept, tokens } = fitToBudget(matches, cfg.max_tokens);
 