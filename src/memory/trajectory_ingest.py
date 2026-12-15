```js
/**
 * knowledge-hook.js
 *
 * Post-task hook: persists every completed task as a structured knowledge
 * entry so that signal from completed work survives process exit.
 *
 * Entry shape:
 *   {
 *     task_signature: string,  // hash of normalized intent + tool sequence
 *     tools_invoked:  string[],
 *     params:         object,
 *     duration_ms:    number,
 *     token_cost:     number,
 *     output_hash:    string,
 *     timestamp:      number,  // epoch ms
 *     seen_count:     number   // incremented on repeat signatures
 *   }
 *
 * Store: knowledge/entries.jsonl (one JSON object per line)
 * Dedupe: on task_signature; repeats increment seen_count instead of appending.
 * Cap: 5000 entries, LRU eviction by least-recently-seen.
 */

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const KNOWLEDGE_DIR = path.join(process.cwd(), 'knowledge');
const ENTRIES_PATH = path.join(KNOWLEDGE_DIR, 'entries.jsonl');
const MAX_ENTRIES = 5000;

/** Stable hash used for task_signature and output_hash. */
function hash(input) {
  return crypto
    .createHash('sha256')
    .update(typeof input === 'string' ? input : JSON.stringify(input))
    .digest('hex')
    .slice(0, 16);
}

/**
 * Normalize an intent string so that trivial phrasing differences collapse:
 * lowercase, collapse whitespace, strip punctuation, drop stop words.
 */
function normalizeIntent(intent) {
  const STOP = new Set(['the', 'a', 'an', 'to', 'for', 'of', 'and', 'on', 'in', 'with']);
  return String(intent || '')
    .toLowerCase()
    .replace(/[^\w\s]/g, ' ')
    .split(/\s+/)
    .filter((t) => t && !STOP.has(t))
    .join(' ');
}

/**
 * Normalize a tool sequence to a comparable form: names only, in order,
 * with argument keys sorted so key ordering does not affect the signature.
 */
function normalizeToolSequence(tools) {
  return (tools || []).map((t) => {
    const name = typeof t === 'string' ? t : t.name;
    const args = typeof t === 'string' ? {} : t.params || t.args || {};
    const keys = Object.keys(args).sort();
    return `${name}(${keys.map((k) => `${k}=${hash(args[k])}`).join(',')})`;
  });
}

/** task_signature = normalized intent + normalized tool sequence, hashed. */
function taskSignature(intent, tools) {
  return hash(`${normalizeIntent(intent)}::${normalizeToolSequence(tools).join('>')}`);
}

/** Load the store into an in-memory index keyed by task_signature. */
function loadStore() {
  const entries = new Map();
  if (!fs.existsSync(ENTRIES_PATH)) return entries;
  const raw = fs.readFileSync(ENTRIES_PATH, 'utf8');
  for (const line of raw.split('\n')) {
    if (!line.trim()) continue;
    try {
      const e = JSON.parse(line);
      if (e && e.task_signature) entries.set(e.task_signature, e);
    } catch {
      /* skip corrupt line */
    }
  }
  return entries;
}

/** Persist the store, applying LRU eviction by least-recently-seen. */
function saveStore(entries) {
  if (entries.size > MAX_ENTRIES) {
    const byRecency = [...entries.values()].sort((a, b) => b.timestamp - a.timestamp);
    const kept = new Map(byRecency.slice(0, MAX_ENTRIES).map((e) => [e.task_signature, e]));
    entries.clear();
    for (const [k, v] of kept) entries.set(k, v);
  }
  fs.mkdirSync(KNOWLEDGE_DIR, { recursive: true });
  const lines = [...entries.values()].map((e) => JSON.stringify(e)).join('\n');
  const tmp = `${ENTRIES_PATH}.tmp`;
  fs.writeFileSync(tmp, lines ? `${lines}\n` : '');
  fs.renameSync(tmp, ENTRIES_PATH);
}

/**
 * Post-task hook.
 * @param {object} task
 * @param {string}   task.intent        raw task intent
 * @param {Array}    task.tools         tool invocations (names and/or {name, params})
 * @param {object}   [task.params]      task-level params
 * @param {number}   [task.duration_ms]
 * @param {number}   [task.token_cost]
 * @param {*}        [task.output]      task output; hashed, never stored raw
 */
function onTaskComplete(task) {
  const signature = taskSignature(task.intent, task.tools);
  const now = Date.now();
  const store = loadStore();

  const entry = {
    task_signature: signature,
    tools_invoked: normalizeToolSequence(task.tools).map((t) => t.split('(')[0]),
    params: task.params || {},
    duration_ms: task.duration_ms || 0,
    token_cost: task.token_cost || 0,
    output_hash: hash(task.output),
    timestamp: now,
    seen_count: 1,
  };

  const existing = store.get(signature);
  if (existing) {
    existing.seen_count += 1;
    existing.timestamp = now;
    existing.output_hash = entry.output_hash;
  } else {
    store.set(signature, entry);
  }

  saveStore(store);
  return entry;
}

module.exports = { onTaskComplete, taskSignature, ENTRIES_PATH, MAX_ENTRIES };
```