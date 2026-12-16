```tsx
import React, { useMemo } from 'react';

/**
 * Dashboard widget: "Learning Loop"
 *
 * Surfaces the four numbers that tell us whether the knowledge base is
 * actually learning, plus a 7-day sparkline of daily activity:
 *
 *   1. entries added            — new KB entries created in the window
 *   2. entries retrieved        — KB entries pulled into a task context
 *   3. KB utilization rate      — (retrieved AND cited) / total tasks
 *   4. near-miss vs hard-failure — soft misses (recovered) vs. hard misses
 *
 * The footer carries a drill-down link into the top 3 KB_GAP clusters
 * produced by the reflection rule.
 */

// ---------------------------------------------------------------- types

export type KbGapCluster = {
  id: string;
  /** Canonical gap label emitted by the reflection rule, e.g. "KB_GAP:auth-retry-semantics". */
  label: string;
  /** How many tasks fell into this cluster. */
  occurrences: number;
  /** Share of all gaps in the window, 0..1. */
  share: number;
  /** Route the drill-down link points at. */
  href: string;
};

export type LearningLoopDay = {
  /** ISO date, YYYY-MM-DD. */
  date: string;
  entriesAdded: number;
  entriesRetrieved: number;
};

export type LearningLoopMetrics = {
  windowDays: number;
  entriesAdded: number;
  entriesRetrieved: number;
  totalTasks: number;
  /** Tasks where a retrieved entry was actually cited in the output. */
  retrievedAndCited: number;
  nearMissCount: number;
  hardFailureCount: number;
  daily: LearningLoopDay[];
  topGapClusters: KbGapCluster[];
};

// ------------------------------------------------------------ derivations

/** (retrieved-and-cited / total tasks), guarded against an empty window. */
export function kbUtilizationRate(m: LearningLoopMetrics): number {
  if (m.totalTasks <= 0) return 0;
  return m.retrievedAndCited / m.totalTasks;
}

/** near-miss : hard-failure ratio, rendered as "12 : 3". */
export function nearMissRatio(m: LearningLoopMetrics): string {
  return `${m.nearMissCount} : ${m.hardFailureCount}`;
}

// ------------------------------------------------------------- sparkline

function Sparkline({
  values,
  width = 132,
  height = 28,
  stroke = 'currentColor',
}: {
  values: number[];
  width?: number;
  height?: number;
  stroke?: string;
}): React.ReactElement {
  const path = useMemo(() => {
    if (values.length === 0) return '';
    const max = Math.max(1, ...values);
    const min = Math.min(0, ...values);
    const span = max - min || 1;
    const step = values.length > 1 ? width / (values.length - 1) : width;
    return values
      .map((v, i) => {
        const x = i * step;
        const y = height - ((v - min) / span) * (height - 2) - 1;
        return `${i === 0 ? 'M' : 'L'}${x.toFixed(2)},${y.toFixed(2)}`;
      })
      .join(' ');
  }, [values, width, height]);

  return (
    <svg
      className="ll-sparkline"
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={`7-day trend, ${values.length} points`}
    >
      <path d={path} fill="none" stroke={stroke} strokeWidth={1.5} strokeLinejoin="round" />
    </svg>
  );
}

// ---------------------------------------------------------------- widget

export function LearningLoopWidget({
  metrics,
  onDrillDown,
}: {
  metrics: LearningLoopMetrics;
  onDrillDown?: (cluster: KbGapCluster) => void;
}): React.ReactElement {
  const utilization = kbUtilizationRate(metrics);
  const sparkValues = metrics.daily.map((d) => d.entriesAdded + d.entriesRetrieved);
  const top3 = metrics.topGapClusters.slice(0, 3);

  return (
    <section className="ll-widget" aria-labelledby="ll-title">
      <header className="ll-widget__header">
        <h3 id="ll-title">Learning Loop</h3>
        <span className="ll-widget__window">last {metrics.windowDays} days</span>
      </header>

      <div className="ll-widget__numbers">
        <div className="ll-stat">
          <span className="ll-stat__value">{metrics.entriesAdded}</span>
          <span className="ll-stat__label">entries added</span>
        </div>

        <div className="ll-stat">
          <span className="ll-stat__value">{metrics.entriesRetrieved}</span>
          <span className="ll-stat__label">entries retrieved</span>
        </div>

        <div className="ll-stat">
          <span className="ll-stat__value">{(utilization * 100).toFixed(1)}%</span>
          <span className="ll-stat__label">
            KB utilization ({metrics.retrievedAndCited}/{metrics.totalTasks} tasks)
          </span>
        </div>

        <div className="ll-stat ll-stat--split">
          <span className="ll-stat__value">{metrics.nearMissCount}</span>
          <span className="ll-stat__sep">/</span>
          <span className="ll-stat__value ll-stat__value--warn">{metrics.hardFailureCount}</span>
          <span className="ll-stat__label">near-miss / hard-failure</span>
        </div>
      </div>

      <div className="ll-widget__spark">
        <Sparkline values={sparkValues} />
        <span className="ll-widget__spark-caption">7-day activity</span>
      </div>

      <footer className="ll-widget__footer">
        <span className="ll-widget__footer-label">Top KB_GAP clusters:</span>
        {top3.length === 0 ? (
          <span className="ll-widget__empty">no gaps recorded</span>
        ) : (
          <ol className="ll-widget__clusters">
            {top3.map((c) => (
              <li key={c.id}>
                <a
                  href={c.href}
                  onClick={(e) => {
                    if (onDrillDown) {
                      e.preventDefault();
                      onDrillDown(c);
                    }
                  }}
                  title={`${c.occurrences} occurrences · ${(c.share * 100).toFixed(0)}% of gaps`}
                >
                  {c.label}
                  <span className="ll-widget__cluster-count">({c.occurrences})</span>
                </a>
              </li>
            ))}
          </ol>
        )}
      </footer>
    </section>
  );
}

export default LearningLoopWidget;
```