```ts
// src/core/TaskRunner.ts
import { EventEmitter } from 'events';

export type TaskStatus = 'success' | 'error' | 'cancelled';

export interface ToolCallRecord {
  tool: string;
  args_hash?: string;
  duration_ms?: number;
}

export interface TaskContext {
  task_id: string;
  task_type: string;
  tool_calls: ToolCallRecord[];
  latency_ms: number;
  tokens_used: number;
  prompt_hash: string;
  output_checksum: string;
}

export interface TaskResult extends TaskContext {
  status: TaskStatus;
  output?: unknown;
}

export interface LessonRecord {
  task_id: string;
  task_type: string;
  tool_calls: string[];
  latency_ms: number;
  tokens_used: number;
  prompt_hash: string;
  output_checksum: string;
  extracted_pattern: string | null;
}

export interface RecipeEntry {
  id: string;
  type: 'successful_pattern';
  task_type: string;
  tool_sequence: string[];
  confidence: number;
  occurrences: number;
  created_from: string[];
}

export interface KnowledgeBase {
  appendLesson(lesson: LessonRecord): void | Promise<void>;
  appendRecipe(recipe: RecipeEntry): void | Promise<void>;
}

/**
 * Post-task hook. Runs after every task that finishes with status === 'success'
 * and distils a `lesson` record into the knowledge base. When the same
 * (task_type, tool_sequence) tuple has been observed >= 3 times, a reusable
 * recipe entry is auto-generated with type='successful_pattern' and
 * confidence = occurrences / total.
 */
export class PostTaskLessonHook {
  private readonly kb: KnowledgeBase;
  private readonly minOccurrences = 3;
  private readonly seen = new Map<string, { task_type: string; tool_sequence: string[]; task_ids: string[] }>();
  private total = 0;

  constructor(kb: KnowledgeBase) {
    this.kb = kb;
  }

  private static tupleKey(taskType: string, toolSequence: string[]): string {
    return `${taskType}::${toolSequence.join('>')}`;
  }

  private static checksum(result: TaskResult): string {
    return result.output_checksum;
  }

  private static extractPattern(taskType: string, toolSequence: string[]): string | null {
    if (toolSequence.length === 0) return null;
    return `${taskType}:${toolSequence.join('->')}`;
  }

  /** Fire-and-forget entry point. Never throws, never blocks the caller. */
  handle(result: TaskResult): void {
    if (!result || result.status !== 'success') return;
    // Non-blocking: deliberately not awaited.
    void this.record(result).catch(() => undefined);
  }

  private async record(result: TaskResult): Promise<void> {
    try {
      const toolSequence = (result.tool_calls ?? []).map((c) => c.tool);
      const key = PostTaskLessonHook.tupleKey(result.task_type, toolSequence);

      const bucket = this.seen.get(key) ?? {
        task_type: result.task_type,
        tool_sequence: toolSequence,
        task_ids: [],
      };
      bucket.task_ids.push(result.task_id);
      this.seen.set(key, bucket);
      this.total += 1;

      const lesson: LessonRecord = {
        task_id: result.task_id,
        task_type: result.task_type,
        tool_calls: toolSequence,
        latency_ms: result.latency_ms,
        tokens_used: result.tokens_used,
        prompt_hash: result.prompt_hash,
        output_checksum: PostTaskLessonHook.checksum(result),
        extracted_pattern: PostTaskLessonHook.extractPattern(result.task_type, toolSequence),
      };

      await this.kb.appendLesson(lesson);

      const occurrences = bucket.task_ids.length;
      if (occurrences >= this.minOccurrences) {
        const recipe: RecipeEntry = {
          id: `recipe:${key}`,
          type: 'successful_pattern',
          task_type: result.task_type,
          tool_sequence: toolSequence,
          confidence: occurrences / Math.max(this.total, 1),
          occurrences,
          created_from: [...bucket.task_ids],
        };
        await this.kb.appendRecipe(recipe);
      }
    } catch {
      // Swallow: a lesson must never be able to fail a task.
    }
  }
}

export type OnTaskComplete = (result: TaskResult) => void;

export interface TaskRunnerOptions {
  knowledgeBase?: KnowledgeBase;
  onTaskComplete?: OnTaskComplete;
}

export class TaskRunner extends EventEmitter {
  private readonly hook: PostTaskLessonHook | null;
  private readonly externalHook: OnTaskComplete | null;

  constructor(options: TaskRunnerOptions = {}) {
    super();
    this.hook = options.knowledgeBase ? new PostTaskLessonHook(options.knowledgeBase) : null;
    this.externalHook = options.onTaskComplete ?? null;
  }

  async run(task: TaskContext, fn: () => Promise<unknown>): Promise<TaskResult> {
    const started = Date.now();
    let result: TaskResult;
    try {
      const output = await fn();
      result = {
        ...task,
        status: 'success',
        latency_ms: Date.now() - started,
        output,
      };
    } catch (err) {
      result = { ...task, status: 'error', latency_ms: Date.now() - started };
    }

    this.complete(result);
    return result;
  }

  /**
   * Wires the post-task hook. Non-blocking and fully guarded: it can never
   * fail or delay the task that triggered it.
   */
  private complete(result: TaskResult): void {
    try {
      this.hook?.handle(result);
      this.externalHook?.(result);
      this.emit('taskComplete', result);
    } catch {
      // Swallow.
    }
  }
}
```