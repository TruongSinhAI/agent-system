```ts
// kb-context.ts
// Knowledge-base retrieval + prompt-context assembly.

export type KbStatus = 'ok' | 'empty' | 'error' | 'disabled';

export interface KbEntry {
  id: string;
  text: string;
  score?: number;
}

export interface KbQueryResult {
  entries: KbEntry[];
  status: KbStatus;
  shortCircuited: boolean;
}

export interface PromptContextBlock {
  kb_status: KbStatus;
  kb_results: KbEntry[];
  kb_notice?: string;
}

export interface SessionState {
  /** Guards the one-time-per-session empty-KB notice. */
  emptyKbNoticeEmitted: boolean;
}

const EMPTY_KB_NOTICE =
  'Note: the knowledge base returned no entries for this query. ' +
  'Answer from general knowledge and say that no KB material was available.';

/**
 * Query path. A 0-entry KB short-circuits BEFORE any embedding or
 * vector-search work happens, so we never pay for an encode/search
 * round-trip that cannot return results.
 */
export async function queryKb(
  query: string,
  kb: { count(): Promise<number>; search(q: string, k?: number): Promise<KbEntry[]> },
  session: SessionState,
  opts: { topK?: number } = {},
): Promise<KbQueryResult> {
  if (!kb) {
    return { entries: [], status: 'disabled', shortCircuited: true };
  }

  // --- short-circuit guard: skip embedding + search entirely ---
  let available = 0;
  try {
    available = await kb.count();
  } catch {
    return { entries: [], status: 'error', shortCircuited: true };
  }

  if (available === 0) {
    if (!session.emptyKbNoticeEmitted) {
      session.emptyKbNoticeEmitted = true; // one-time-per-session
    }
    return { entries: [], status: 'empty', shortCircuited: true };
  }

  // --- only reached when the KB is non-empty ---
  const entries = await kb.search(query, opts.topK);
  if (entries.length === 0) {
    if (!session.emptyKbNoticeEmitted) {
      session.emptyKbNoticeEmitted = true;
    }
    return { entries: [], status: 'empty', shortCircuited: false };
  }

  return { entries, status: 'ok', shortCircuited: false };
}

/**
 * Builds the prompt context block. An empty KB yields an explicit
 * `kb_status = 'empty'` plus the session-scoped notice, instead of a
 * silently injected empty results section.
 */
export function buildPromptContextBlock(
  result: KbQueryResult,
  session: SessionState,
): PromptContextBlock {
  const block: PromptContextBlock = {
    kb_status: result.status,
    kb_results: result.entries,
  };

  if (result.status === 'empty') {
    if (!session.emptyKbNoticeEmitted) {
      session.emptyKbNoticeEmitted = true; // one-time-per-session
    }
    block.kb_notice = EMPTY_KB_NOTICE;
    // No <kb_results> section is emitted for an empty KB.
    return block;
  }

  if (result.status === 'ok') {
    block.kb_results = result.entries;
  }

  return block;
}

export function renderPromptContext(block: PromptContextBlock): string {
  const lines: string[] = ['<kb_status>' + block.kb_status + '</kb_status>'];
  if (block.kb_notice) {
    lines.push('<kb_notice>' + block.kb_notice + '</kb_notice>');
  }
  if (block.kb_status === 'ok' && block.kb_results.length > 0) {
    lines.push('<kb_results>');
    for (const e of block.kb_results) {
      lines.push('<entry id="' + e.id + '">' + e.text + '</entry>');
    }
    lines.push('</kb_results>');
  }
  return lines.join('\n');
}

export function newSession(): SessionState {
  return { emptyKbNoticeEmitted: false };
}
```