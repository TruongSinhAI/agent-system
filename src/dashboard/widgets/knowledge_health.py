```tsx
// KnowledgeHealthDashboard.tsx
//
// 'Knowledge Health' dashboard widget.
//
// Panels:
//   1. KB size + 30-day growth sparkline
//   2. Retrieval hit rate (% of tasks with >= 1 matched KB entry)
//   3. Top 10 most-reused entries / 10 never-reused entries
//   4. Playbook coverage (% of task volume covered by an existing playbook)
//
// Red banner is shown when:
//   - retrieval hit rate < 20%, OR
//   - never-reused entries exceed 50% of the KB.

import React, { useMemo } from 'react';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface KbEntry {
  id: string;
  title: string;
  reuseCount: number;
  lastUsedAt?: string | null;
}

export interface DailyKbCount {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Total KB entries on that date */
  count: number;
}

export interface KnowledgeHealthData {
  /** Current number of KB entries */
  kbSize: number;
  /** Last 30 daily KB counts, oldest first */
  growth30d: DailyKbCount[];
  /** Total tasks observed in the window */
  taskCount: number;
  /** Tasks where at least one KB entry was matched */
  tasksWithHit: number;
  /** Entries ranked by reuse, most reused first */
  entries: KbEntry[];
  /** Tasks covered by an existing playbook */
  tasksCoveredByPlaybook: number;
}

export interface KnowledgeHealthThresholds {
  /** Hit rate below this triggers the red banner. Default 0.20 (20%) */
  hitRateFloor: number;
  /** Never-reused share above this triggers the red banner. Default 0.50 (50%) */
  neverReusedCeiling: number;
}

export interface KnowledgeHealthDashboardProps {
  data: KnowledgeHealthData;
  thresholds?: Partial<KnowledgeHealthThresholds>;
  onEntryClick?: (entryId: string) => void;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const DEFAULT_THRESHOLDS: KnowledgeHealthThresholds = {
  hitRateFloor: 0.2,
  neverReusedCeiling: 0.5,
};

const pct = (n: number) => `${(n * 100).toFixed(1)}%`;

function sparklinePath(
  values: number[],
  width: number,
  height: number,
  pad = 2
): string {
  if (values.length === 0) return '';
  if (values.length === 1) {
    const y = height / 2;
    return `M ${pad} ${y} L ${width - pad} ${y}`;
  }
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const innerW = width - pad * 2;
  const innerH = height - pad * 2;
  return values
    .map((v, i) => {
      const x = pad + (i / (values.length - 1)) * innerW;
      const y = pad + innerH - ((v - min) / span) * innerH;
      return `${i === 0 ? 'M' : 'L'} ${x.toFixed(2)} ${y.toFixed(2)}`;
    })
    .join(' ');
}

// ---------------------------------------------------------------------------
// Sub-components
// ---------------------------------------------------------------------------

const Panel: React.FC<{
  title: string;
  children: React.ReactNode;
  className?: string;
}> = ({ title, children, className }) => (
  <section
    className={`kh-panel ${className ?? ''}`}
    style={{
      border: '1px solid #d7dce3',
      borderRadius: 8,
      padding: 12,
      background: '#fff',
      display: 'flex',
      flexDirection: 'column',
      gap: 8,
      minWidth: 0,
    }}
  >
    <h3 style={{ margin: 0, fontSize: 13, fontWeight: 600, color: '#333' }}>
      {title}
    </h3>
    {children}
  </section>
);

const Sparkline: React.FC<{ values: number[]; width?: number; height?: number }> = ({
  values,
  width = 220,
  height = 40,
}) => {
  const d = sparklinePath(values, width, height);
  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="30-day KB growth sparkline"
      style={{ display: 'block' }}
    >
      <path d={d} fill="none" stroke="#2f6fed" strokeWidth={1.5} />
    </svg>
  );
};

const Metric: React.FC<{
  label: string;
  value: string;
  tone?: 'ok' | 'warn' | 'bad';
}> = ({ label, value, tone = 'ok' }) => {
  const color =
    tone === 'bad' ? '#c0392b' : tone === 'warn' ? '#b7791f' : '#1f7a3d';
  return (
    <div style={{ display: 'flex', flexDirection: 'column' }}>
      <span style={{ fontSize: 11, color: '#666' }}>{label}</span>
      <span style={{ fontSize: 22, fontWeight: 700, color }}>{value}</span>
    </div>
  );
};

const RedBanner: React.FC<{ reasons: string[] }> = ({ reasons }) => (
  <div
    role="alert"
    className="kh-banner kh-banner--red"
    style={{
      background: '#fdecea',
      border: '1px solid #c0392b',
      borderLeft: '4px solid #c0392b',
      color: '#8e1b12',
      borderRadius: 6,
      padding: '10px 12px',
      fontSize: 13,
    }}
  >
    <strong style={{ display: 'block', marginBottom: 4 }}>
      Knowledge health alert
    </strong>
    <ul style={{ margin: 0, paddingLeft: 18 }}>
      {reasons.map((r) => (
        <li key={r}>{r}</li>
      ))}
    </ul>
  </div>
);

// ---------------------------------------------------------------------------
// Widget
// ---------------------------------------------------------------------------

export const KnowledgeHealthDashboard: React.FC<
  KnowledgeHealthDashboardProps
> = ({ data, thresholds, onEntryClick }) => {
  const t = { ...DEFAULT_THRESHOLDS, ...thresholds };

  const derived = useMemo(() => {
    const hitRate = data.taskCount > 0 ? data.tasksWithHit / data.taskCount : 0;
    const neverReused = data.entries.filter((e) => e.reuseCount === 0);
    const neverReusedShare =
      data.kbSize > 0 ? neverReused.length / data.kbSize : 0;
    const playbookCoverage =
      data.taskCount > 0 ? data.tasksCoveredByPlaybook / data.taskCount : 0;
    const growth =
      data.growth30d.length > 1
        ? data.growth30d[data.growth30d.length - 1].count -
          data.growth30d[0].count
        : 0;

    const bannerReasons: string[] = [];
    if (hitRate < t.hitRateFloor) {
      bannerReasons.push(
        `Retrieval hit rate ${pct(hitRate)} is below the ${pct(
          t.hitRateFloor
        )} floor.`
      );
    }
    if (neverReusedShare > t.neverReusedCeiling) {
      bannerReasons.push(
        `${neverReused.length} of ${data.kbSize} entries (${pct(
          neverReusedShare
        )}) have never been reused, above the ${pct(
          t.neverReusedCeiling
        )} ceiling.`
      );
    }