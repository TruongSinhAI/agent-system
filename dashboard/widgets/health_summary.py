```tsx
/**
 * HealthSummaryWidget
 *
 * A single daily-digest card rendered on the dashboard. Four tiles:
 *   1. Throughput         — tasks today vs. 7-day / 30-day rolling averages + sparkline
 *   2. Effective success  — binary success rate, quality-adjusted score, silent failures
 *   3. Knowledge          — total entries, new today, retrieval hit rate, top-3 playbooks
 *   4. Efficiency         — p95 latency, cost per task, cost trend
 *
 * Also exports:
 *   - `--watch` polling support (useHealthSummary + HealthSummaryRunner)
 *   - the `digest send` action (postDigest) which pushes the card to Slack/email at 09:00 daily
 *   - an explicit empty-state banner when knowledge_entries === 0
 */

import * as React from 'react';

/* ------------------------------------------------------------------ *
 * Types
 * ------------------------------------------------------------------ */

export interface ThroughputMetrics {
  /** Tasks completed today. */
  tasksToday: number;
  /** Rolling 7-day daily average. */
  avg7d: number;
  /** Rolling 30-day daily average. */
  avg30d: number;
  /** Daily task counts, oldest → newest (used for the sparkline). */
  sparkline: number[];
}

export interface SuccessMetrics {
  /** Binary success rate, 0..1. */
  binaryRate: number;
  /** Quality-adjusted score, 0..1 (penalises partial / silent failures). */
  qualityAdjustedScore: number;
  /** Tasks that reported success but produced no verifiable output. */
  silentFailures: number;
}

export interface PlaybookReuse {
  id: string;
  title: string;
  reuseCount: number;
}

export interface KnowledgeMetrics {
  totalEntries: number;
  newToday: number;
  /** Retrieval hit rate, 0..1. */
  retrievalHitRate: number;
  /** Already sorted descending; only the first three are rendered. */
  topPlaybooks: PlaybookReuse[];
}

export interface EfficiencyMetrics {
  p95LatencyMs: number;
  costPerTask: number;
  /** Cost-per-task trend, oldest → newest. */
  costTrend: number[];
}

export interface HealthDigestSnapshot {
  generatedAt: string;
  throughput: ThroughputMetrics;
  success: SuccessMetrics;
  knowledge: KnowledgeMetrics;
  efficiency: EfficiencyMetrics;
}

export type DigestTransport = 'slack' | 'email';

export interface DigestSendOptions {
  transport: DigestTransport;
  slackWebhookUrl?: string;
  emailRecipients?: string[];
  /** Local wall-clock hour the digest is scheduled for. Default 9 (09:00). */
  scheduledHour?: number;
  scheduledMinute?: number;
  timezone?: string;
}

/* ------------------------------------------------------------------ *
 * Formatting helpers
 * ------------------------------------------------------------------ */

const pct = (v: number): string => `${(v * 100).toFixed(1)}%`;
const money = (v: number): string => `$${v.toFixed(2)}`;
const ms = (v: number): string => (v >= 1000 ? `${(v / 1000).toFixed(2)}s` : `${Math.round(v)}ms`);

const deltaLabel = (today: number, baseline: number): { text: string; tone: 'up' | 'down' | 'flat' } => {
  if (baseline <= 0) return { text: 'no baseline', tone: 'flat' };
  const delta = (today - baseline) / baseline;
  if (Math.abs(delta) < 0.02) return { text: 'flat vs baseline', tone: 'flat' };
  return {
    text: `${delta > 0 ? '+' : '−'}${Math.abs(delta * 100).toFixed(0)}% vs baseline`,
    tone: delta > 0 ? 'up' : 'down',
  };
};

/* ------------------------------------------------------------------ *
 * Sparkline
 * ------------------------------------------------------------------ */

interface SparklineProps {
  values: number[];
  width?: number;
  height?: number;
  label?: string;
}

export const Sparkline: React.FC<SparklineProps> = ({ values, width = 120, height = 28, label }) => {
  if (!values.length) {
    return <span className="sparkline sparkline--empty" aria-hidden="true" />;
  }

  const max = Math.max(...values);
  const min = Math.min(...values);
  const span = max - min || 1;
  const step = values.length > 1 ? width / (values.length - 1) : width;

  const points = values
    .map((v, i) => {
      const x = i * step;
      const y = height - ((v - min) / span) * (height - 2) - 1;
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(' ');

  return (
    <svg
      className="sparkline"
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={label ?? 'Trend sparkline'}
    >
      <polyline
        fill="none"
        stroke="currentColor"
        strokeWidth={1.5}
        strokeLinejoin="round"
        strokeLinecap="round"
        points={points}
      />
    </svg>
  );
};

/* ------------------------------------------------------------------ *
 * Empty-state banner
 * ------------------------------------------------------------------ */

export const KnowledgeEmptyBanner: React.FC = () => (
  <div className="digest-banner digest-banner--empty" role="status">
    <strong>No knowledge captured</strong> — run <code>kb mine --backfill</code> to seed the store.
  </div>
);

/* ------------------------------------------------------------------ *
 * Tiles
 * ------------------------------------------------------------------ */

const ThroughputTile: React.FC<{ metrics: ThroughputMetrics }> = ({ metrics }) => {
  const vs7 = deltaLabel(metrics.tasksToday, metrics.avg7d);
