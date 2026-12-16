```js
/**
 * KBInitializer — automatic knowledge-base bootstrap.
 *
 * Seeds a 0-entry knowledge store from task execution traces so the KB is
 * never cold-started by hand.
 *
 *   KBInitializer.seed({ source: 'task_log', window: '7d' })
 *
 * Extraction targets:
 *   (a) task type -> winning prompt / parameter combination
 *   (b) repeated argument patterns
 *   (c) per-tool success rates
 *
 * Entries are written as typed records:
 *   { id, kind: 'pattern'|'heuristic'|'fact',
 *     trigger: { task_type, tool }, payload,
 *     confidence, source_task_ids, created_at }
 *
 * Storage:
 *   data/kb/seed.jsonl   — append-only record log
 *   data/kb/index.json   — append-only index (id -> offset/length/kind/trigger)
 *
 * Scheduling:
 *   runs on startup when entry count < 10, and nightly via cron.
 */

'use strict';

const fs = require('fs');
const fsp = fs.promises;
const path = require('path');
const crypto = require('crypto');

const KB_DIR = path.join('data', 'kb');
const SEED_FILE = path.join(KB_DIR, 'seed.jsonl');
const INDEX_FILE = path.join(KB_DIR, 'index.json');

const STARTUP_THRESHOLD = 10;
const NIGHTLY_CRON = '0 3 * * *'; // 03:00 daily
const WINDOW_MS = { '24h': 864e5, '7d': 6048e5, '30d': 2592e6 };

const MIN_SAMPLES = 3;          // minimum traces behind a derived entry
const CONFIDENCE_FLOOR = 0.5;   // discard entries below this
const MAX_SOURCE_IDS = 50;      // cap source_task_ids per entry

/* ------------------------------------------------------------------ */
/* helpers                                                             */
/* ------------------------------------------------------------------ */

const nowISO = () => new Date().toISOString();

function uid(kind) {
  return `kb_${kind}_${Date.now().toString(36)}_${crypto
    .randomBytes(6)
    .toString('hex')}`;
}

function parseWindow(window) {
  if (window == null) return WINDOW_MS['7d'];
  if (typeof window === 'number') return window;
  if (!(window in WINDOW_MS)) {
    throw new Error(`KBInitializer: unknown window '${window}'`);
  }
  return WINDOW_MS[window];
}

function stableKey(obj) {
  return JSON.stringify(obj, Object.keys(obj).sort());
}

function round(n, p = 3) {
  const f = 10 ** p;
  return Math.round(n * f) / f;
}

/* ------------------------------------------------------------------ */
/* storage                                                             */
/* ------------------------------------------------------------------ */

async function ensureDir() {
  await fsp.mkdir(KB_DIR, { recursive: true });
}

/** Append-only index: never rewritten, only appended to. */
async function readIndex() {
  try {
    const raw = await fsp.readFile(INDEX_FILE, 'utf8');
    const parsed = JSON.parse(raw || '{"entries":[]}');
    return { entries: Array.isArray(parsed.entries) ? parsed.entries : [] };
  } catch (err) {
    if (err.code !== 'ENOENT') throw err;
    return { entries: [] };
  }
}

async function appendIndex(records) {
  await ensureDir();
  const lines = records
    .map((r) => JSON.stringify(r))
    .join('\n');
  await fsp.appendFile(INDEX_FILE, lines + '\n', 'utf8');
}

async function appendSeed(records) {
  await ensureDir();
  const lines = records.map((r) => JSON.stringify(r)).join('\n');
  await fsp.appendFile(SEED_FILE, lines + '\n', 'utf8');
}

/* ------------------------------------------------------------------ */
/* trace loading                                                       */
/* ------------------------------------------------------------------ */

/**
 * Load task execution traces. Override via KBInitializer.setTraceSource(fn)
 * to plug in a real task log store; the default reads data/kb/traces.jsonl.
 */
const DEFAULT_TRACE_FILE = path.join(KB_DIR, 'traces.jsonl');
let traceSource = async () => {
  try {
    const raw = await fsp.readFile(DEFAULT_TRACE_FILE, 'utf8');
    return raw
      .split('\n')
      .filter(Boolean)
      .map((l) => {
        try {
          return JSON.parse(l);
        } catch {
          return null;
        }
      })
      .filter(Boolean);
  } catch (err) {
    if (err.code === 'ENOENT') return [];
    throw err;
  }
};

/* ------------------------------------------------------------------ */
/* extraction                                                          */
/* ------------------------------------------------------------------ */

/** (a) task type -> winning prompt/parameter combination. */
function extractWinningCombos(traces) {
  const byType = new Map();
  for (const t of traces) {
    if (!t || !t.task_type || !t.success) continue;
    const combo = {
      prompt: t.prompt_template || t.prompt || null,
      params: t.params || t.parameters || {},
    };
    const key = `${t.task_type}|${stableKey(combo)}`;
    if (!byType.has(key)) {
      byType.set(key, { task_type: t.task_type, combo, ids: [] });
    }
    byType.get(key).ids.push(t.id);
  }

  const winners = new Map();
  for (const rec of byType.values()) {
    const cur = winners.get(rec.task_type);
    if (!cur || rec.ids.length > cur.ids.length) winners.set(rec.task_type, rec);
  }

  const out = [];
  for (const [task_type, rec] of winners) {
    if (rec.ids.length < MIN_SAMPLES) continue;
    out.push({
      kind: 'pattern',
      trigger: { task_type, tool: null },
      payload: {
        rule: 'use_winning_combination',
        prompt: rec.combo.prompt,
        params: rec.combo.params,
        observed_wins: rec.ids.length,
      },
      confidence: round(Math.min(0.95, 0.5 + rec.ids.length / 100)),
      source_task_ids: rec.ids.slice(0, MAX_SOURCE_IDS),
    });
  }
  return out;
}

/** (b) repeated argument patterns. */
function extractArgumentPatterns(traces) {
  const buckets = new Map();
  for (const t of traces) {
    if (!t || !t.tool || !t.args) continue;
    const key = `${t.task_type || '*'}|${t.tool}`;
    if (!buckets.has(key)) buckets.set(key, { key, task_type: t.task_type || null, tool: t.tool, freq: new Map(), ids: [] });
    const b = buckets.get(key);
    for (const [k, v] of Object.entries(t.args)) {
      const fk = `${k}=${typeof v === 'object' ? stableKey(v) : String(v)}`;
      b.freq.set(fk, (b.freq.get(fk) || 0) + 1);
    }
    b.ids.push(t.id);
  }

  const out = [];
  for (const b of buckets.values()) {
    const total = b.ids.length;
    if (total < MIN_SAMPLES) continue;
    const repeated = [...b.freq.entries()]
      .filter(([, n]) => n / total >= 0.6)
      .sort((x, y) => y[1] - x[1])
      .slice(0, 12)
      .map(([k, n]) => ({ arg: k, frequency: n, rate: round(n / total) }));
    if (!repeated.length) continue;
    out.push({
      kind: 'heuristic',
      trigger: { task_type: b.task_type, tool: b.tool },
      payload: {
        rule: 'repeated_argument_pattern',
        repeated,
        sample_size: total,
      },
      confidence: round(0.5 + repeated[0].rate / 