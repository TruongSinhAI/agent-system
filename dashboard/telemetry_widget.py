```tsx
// SystemHealthWidget.tsx
// 'System Health' dashboard widget.
// Renders four panels beyond the existing success-rate panel:
//   (a) p50/p95 latency per intent type
//   (b) token cost per task with 7-day trend
//   (c) retry / duplicate-call rate per tool
//   (d) knowledge retrieval hit rate with avg rank of retrieved playbook
// Red flags:
//   - p95 latency up >25% week-over-week
//   - retrieval hit rate <30% while the base (corpus size) is growing

import React, { useMemo } from 'react';

type IntentType = 'booking' | 'troubleshooting' | 'billing' | 'escalation' | 'smalltalk';

interface LatencyBucket {
  intent: IntentType;
  p50Ms: number;
  p95Ms: number;
  p95MsPrevWeek: number;
  samples: number;
}

interface TokenCostPoint {
  day: string; // ISO date
  tokenCostPerTask: number;
}

interface ToolCallStats {
  tool: string;
  calls: number;
  retries: number;
  duplicateCalls: number; // identical (tool, args) within dedupe window
}

interface RetrievalStats {
  hitRate: number; // 0..1
  avgRank: number; // 1 = top result
  baseSize: number; // playbook count
  baseSizePrev: number;
}

interface SystemHealthData {
  latency: LatencyBucket[];
  tokenCostTrend: TokenCostPoint[];
  tools: ToolCallStats[];
  retrieval: RetrievalStats;
}

const P95_WOW_THRESHOLD = 0.25; // >25% week-over-week
const HIT_RATE_FLOOR = 0.3;

const pct = (n: number) => `${(n * 100).toFixed(1)}%`;
const wow = (cur: number, prev: number) => (prev === 0 ? Infinity : (cur - prev) / prev);

function Flag({ children }: { children: React.ReactNode }) {
  return (
    <span role="alert" className="sh-flag sh-flag--red">
      ⚠ {children}
    </span>
  );
}

export function SystemHealthWidget({ data }: { data: SystemHealthData }) {
  const latencyFlags = useMemo(
    () =>
      data.latency
        .filter((b) => wow(b.p95Ms, b.p95MsPrevWeek) > P95_WOW_THRESHOLD)
        .map((b) => `${b.intent} +${pct(wow(b.p95Ms, b.p95MsPrevWeek))}`),
    [data.latency]
  );

  const baseGrowing = data.retrieval.baseSize > data.retrieval.baseSizePrev;
  const hitRateFlag = data.retrieval.hitRate < HIT_RATE_FLOOR && baseGrowing;

  const costTrend = data.tokenCostTrend.map((p) => p.tokenCostPerTask);
  const costDelta =
    costTrend.length > 1
      ? (costTrend[costTrend.length - 1] - costTrend[0]) / (costTrend[0] || 1)
      : 0;

  return (
    <section className="sh-widget" aria-label="System Health">
      <header className="sh-widget__header">
        <h2>System Health</h2>
        {latencyFlags.map((f) => (
          <Flag key={f}>p95 latency {f} week-over-week</Flag>
        ))}
        {hitRateFlag && (
          <Flag>
            retrieval hit rate {pct(data.retrieval.hitRate)} below {pct(HIT_RATE_FLOOR)} while base
            grows {data.retrieval.baseSizePrev} → {data.retrieval.baseSize}
          </Flag>
        )}
      </header>

      {/* (a) p50/p95 latency per intent type */}
      <div className="sh-panel" data-panel="latency">
        <h3>p50 / p95 latency by intent</h3>
        <table>
          <thead>
            <tr>
              <th>Intent</th>
              <th>p50 (ms)</th>
              <th>p95 (ms)</th>
              <th>p95 WoW</th>
              <th>Samples</th>
            </tr>
          </thead>
          <tbody>
            {data.latency.map((b) => {
              const d = wow(b.p95Ms, b.p95MsPrevWeek);
              return (
                <tr key={b.intent} className={d > P95_WOW_THRESHOLD ? 'is-flagged' : undefined}>
                  <td>{b.intent}</td>
                  <td>{b.p50Ms}</td>
                  <td>{b.p95Ms}</td>
                  <td>{Number.isFinite(d) ? (d > 0 ? '+' : '') + pct(d) : 'n/a'}</td>
                  <td>{b.samples}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {/* (b) token cost per task with 7-day trend */}
      <div className="sh-panel" data-panel="token-cost">
        <h3>Token cost per task — 7-day trend</h3>
        <ol className="sh-sparkline" aria-label="7 day token cost per task">
          {data.tokenCostTrend.map((p) => (
            <li key={p.day} title={`${p.day}: ${p.tokenCostPerTask}`}>
              {p.tokenCostPerTask.toFixed(3)}
            </li>
          ))}
        </ol>
        <p>
          7-day change: {costDelta > 0 ? '+' : ''}
          {pct(costDelta)}
        </p>
      </div>

      {/* (c) retry / duplicate-call rate per tool */}
      <div className="sh-panel" data-panel="tool-retries">
        <h3>Retry &amp; duplicate-call rate by tool</h3>
        <table>
          <thead>
            <tr>
              <th>Tool</th>
              <th>Calls</th>
              <th>Retry rate</th>
              <th>Duplicate rate</th>
            </tr>
          </thead>
          <tbody>
            {data.tools.map((t) => (
              <tr key={t.tool}>
                <td>{t.tool}</td>
                <td>{t.calls}</td>
                <td>{pct(t.retries / (t.calls || 1))}</td>
                <td>{pct(t.duplicateCalls / (t.calls || 1))}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* (d) knowledge retrieval hit rate + avg rank */}
      <div className="sh-panel" data-panel="retrieval">
        <h3>Knowledge retrieval</h3>
        <dl>
          <dt>Hit rate</dt>
          <dd className={hitRateFlag ? 'is-flagged' : undefined}>{pct(data.retrieval.hitRate)}</dd>
          <dt>Avg rank of retrieved playbook</dt>
          <dd>{data.retrieval.avgRank.toFixed(2)}</dd>
          <dt>Base size</dt>
          <dd>
            {data.retrieval.baseSizePrev} → {data.retrieval.baseSize}
          </dd>
        </dl>
      </div>
    </section>
  );
}
```