```tsx
import React, { useMemo } from "react";

/**
 * Dashboard widgets:
 *  - PerTaskTypeBreakdown: per-task-type table with volume, success/unverified
 *    rates, latency percentiles, avg tokens, a daily-volume sparkline per type,
 *    and a red flag when volume > 20 and p95 > 3x median.
 *  - KnowledgeGrowth: knowledge entry count + playbook coverage over last 30 days.
 */

export interface TaskTypeRow {
  task_type: string;
  volume: number;
  success_rate: number; // 0..1
  unverified_rate: number; // 0..1
  median_latency_ms: number;
  p95_latency_ms: number;
  avg_tokens: number;
  daily_volume: number[]; // last 30 days, oldest -> newest
}

export interface KnowledgeGrowthPoint {
  date: string; // ISO date
  entry_count: number;
  playbook_coverage: number; // 0..1
}

const FLAG_VOLUME_THRESHOLD = 20;
const FLAG_P95_MULTIPLIER = 3;

export function isFlagged(row: TaskTypeRow): boolean {
  return (
    row.volume > FLAG_VOLUME_THRESHOLD &&
    row.p95_latency_ms > FLAG_P95_MULTIPLIER * row.median_latency_ms
  );
}

/* ------------------------------ Sparkline ------------------------------ */

const Sparkline: React.FC<{ data: number[]; width?: number; height?: number }> = ({
  data,
  width = 90,
  height = 22,
}) => {
  const path = useMemo(() => {
    if (!data.length) return "";
    const max = Math.max(...data, 1);
    const min = Math.min(...data, 0);
    const span = max - min || 1;
    const step = data.length > 1 ? width / (data.length - 1) : width;
    return data
      .map((v, i) => {
        const x = i * step;
        const y = height - ((v - min) / span) * height;
        return `${i === 0 ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`;
      })
      .join(" ");
  }, [data, width, height]);

  return (
    <svg width={width} height={height} role="img" aria-label="Daily volume sparkline">
      <path d={path} fill="none" stroke="currentColor" strokeWidth={1.5} />
    </svg>
  );
};

/* ----------------------- PerTaskTypeBreakdown -------------------------- */

export const PerTaskTypeBreakdown: React.FC<{ rows: TaskTypeRow[] }> = ({ rows }) => {
  const pct = (v: number) => `${(v * 100).toFixed(1)}%`;

  return (
    <section className="widget widget--per-task-type-breakdown">
      <h3>Per Task Type Breakdown</h3>
      <table>
        <thead>
          <tr>
            <th>task_type</th>
            <th>volume</th>
            <th>success_rate</th>
            <th>unverified_rate</th>
            <th>median_latency_ms</th>
            <th>p95_latency_ms</th>
            <th>avg_tokens</th>
            <th>daily_volume</th>
            <th>flag</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const flagged = isFlagged(row);
            return (
              <tr key={row.task_type} className={flagged ? "row--flagged" : undefined}>
                <td>{row.task_type}</td>
                <td>{row.volume}</td>
                <td>{pct(row.success_rate)}</td>
                <td>{pct(row.unverified_rate)}</td>
                <td>{row.median_latency_ms}</td>
                <td>{row.p95_latency_ms}</td>
                <td>{row.avg_tokens}</td>
                <td>
                  <Sparkline data={row.daily_volume} />
                </td>
                <td>
                  {flagged ? (
                    <span className="flag flag--red" title="High volume with p95 > 3x median">
                      ⚑
                    </span>
                  ) : (
                    "—"
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </section>
  );
};

/* --------------------------- KnowledgeGrowth --------------------------- */

export const KnowledgeGrowth: React.FC<{ points: KnowledgeGrowthPoint[] }> = ({ points }) => {
  const width = 640;
  const height = 200;
  const pad = 28;

  const { countPath, coveragePath } = useMemo(() => {
    if (!points.length) return { countPath: "", coveragePath: "" };
    const maxCount = Math.max(...points.map((p) => p.entry_count), 1);
    const step = points.length > 1 ? (width - pad * 2) / (points.length - 1) : 0;
    const x = (i: number) => pad + i * step;
    const yCount = (v: number) => height - pad - (v / maxCount) * (height - pad * 2);
    const yCov = (v: number) => height - pad - v * (height - pad * 2);
    return {
      countPath: points.map((p, i) => `${i === 0 ? "M" : "L"}${x(i)},${yCount(p.entry_count)}`).join(" "),
      coveragePath: points
        .map((p, i) => `${i === 0 ? "M" : "L"}${x(i)},${yCov(p.playbook_coverage)}`)
        .join(" "),
    };
  }, [points]);

  return (
    <section className="widget widget--knowledge-growth">
      <h3>Knowledge Growth (last 30 days)</h3>
      <svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label="Knowledge growth chart">
        <path d={countPath} fill="none" stroke="#2f6fed" strokeWidth={2} />
        <path d={coveragePath} fill="none" stroke="#12a150" strokeWidth={2} strokeDasharray="4 3" />
      </svg>
      <ul className="legend">
        <li><span className="swatch" style={{ background: "#2f6fed" }} /> knowledge entry count</li>
        <li><span className="swatch" style={{ background: "#12a150" }} /> playbook coverage</li>
      </ul>
    </section>
  );
};

export default PerTaskTypeBreakdown;
```