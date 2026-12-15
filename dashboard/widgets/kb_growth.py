import React, { useMemo } from "react";

/**
 * Dashboard widgets.
 *
 * Cards rendered side by side in the dashboard grid:
 *   1. Task Volume      (existing)
 *   2. Success Rate     (existing)
 *   3. KB Growth        (new)
 */

export type DailyCount = { date: string; count: number };

export type TagCount = { tag: string; count: number };

export type KbGrowthData = {
  /** New knowledge entries per day, oldest -> newest, length 30. */
  sparkline: DailyCount[];
  /** Tags ranked by entry count, already truncated to 10. */
  topTags: TagCount[];
  /** Task types seen today. */
  todayTaskTypes: string[];
  /** Task types with >= 1 matching KB entry. */
  coveredTaskTypes: string[];
};

const SPARKLINE_DAYS = 30;
const TOP_TAGS_LIMIT = 10;

/* ------------------------------------------------------------------ */
/* Shared card shell                                                    */
/* ------------------------------------------------------------------ */

type CardProps = {
  title: string;
  figure: string;
  caption?: string;
  children?: React.ReactNode;
};

const Card: React.FC<CardProps> = ({ title, figure, caption, children }) => (
  <section className="dashboard-card" aria-label={title}>
    <header className="dashboard-card__header">
      <h3 className="dashboard-card__title">{title}</h3>
    </header>
    <p className="dashboard-card__figure">{figure}</p>
    {caption && <p className="dashboard-card__caption">{caption}</p>}
    {children}
  </section>
);

/* ------------------------------------------------------------------ */
/* Sparkline                                                            */
/* ------------------------------------------------------------------ */

type SparklineProps = {
  points: DailyCount[];
  width?: number;
  height?: number;
  label?: string;
};

const Sparkline: React.FC<SparklineProps> = ({
  points,
  width = 240,
  height = 40,
  label = "New knowledge entries per day, last 30 days",
}) => {
  const { path, area } = useMemo(() => {
    if (points.length === 0) return { path: "", area: "" };
    const max = Math.max(1, ...points.map((p) => p.count));
    const stepX = points.length > 1 ? width / (points.length - 1) : width;
    const coords = points.map((p, i) => {
      const x = i * stepX;
      const y = height - (p.count / max) * height;
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    });
    const line = `M${coords.join("L")}`;
    return {
      path: line,
      area: `${line}L${width},${height}L0,${height}Z`,
    };
  }, [points, width, height]);

  if (points.length === 0) {
    return <p className="sparkline sparkline--empty">No data</p>;
  }

  return (
    <svg
      className="sparkline"
      viewBox={`0 0 ${width} ${height}`}
      width={width}
      height={height}
      role="img"
      aria-label={label}
      preserveAspectRatio="none"
    >
      <path d={area} className="sparkline__area" />
      <path d={path} className="sparkline__line" fill="none" />
    </svg>
  );
};

/* ------------------------------------------------------------------ */
/* 1. Task volume (existing)                                            */
/* ------------------------------------------------------------------ */

export const TaskVolumeWidget: React.FC<{ total: number; delta: number }> = ({
  total,
  delta,
}) => (
  <Card
    title="Task Volume"
    figure={total.toLocaleString()}
    caption={`${delta >= 0 ? "+" : ""}${delta} vs. previous period`}
  />
);

/* ------------------------------------------------------------------ */
/* 2. Success rate (existing)                                           */
/* ------------------------------------------------------------------ */

export const SuccessRateWidget: React.FC<{ rate: number }> = ({ rate }) => (
  <Card
    title="Success Rate"
    figure={`${rate.toFixed(1)}%`}
    caption="Tasks completed without retry"
  />
);

/* ------------------------------------------------------------------ */
/* 3. KB Growth (new)                                                   */
/* ------------------------------------------------------------------ */

export const KbGrowthWidget: React.FC<{ data: KbGrowthData }> = ({ data }) => {
  const { sparkline, topTags, todayTaskTypes, coveredTaskTypes } = data;

  const coverage =
    todayTaskTypes.length === 0
      ? null
      : (coveredTaskTypes.length / todayTaskTypes.length) * 100;

  const totalEntries = sparkline.reduce((sum, d) => sum + d.count, 0);

  return (
    <Card
      title="KB Growth"
      figure={coverage === null ? "n/a" : `${coverage.toFixed(0)}% coverage`}
      caption={
        coverage === null
          ? "No task types recorded today"
          : `${coveredTaskTypes.length} of ${todayTaskTypes.length} task types have at least one matching KB entry`
      }
    >
      <div className="kb-growth__sparkline">
        <Sparkline points={sparkline.slice(-SPARKLINE_DAYS)} />
        <span className="kb-growth__sparkline-label">
          {totalEntries.toLocaleString()} new entries / {SPARKLINE_DAYS}d
        </span>
      </div>

      <table className="kb-growth__tags">
        <caption className="sr-only">Top {TOP_TAGS_LIMIT} knowledge base tags</caption>
        <thead>
          <tr>
            <th scope="col">Tag</th>
            <th scope="col" className="num">
              Entries
            </th>
          </tr>
        </thead>
        <tbody>
          {topTags.length === 0 && (
            <tr>
              <td colSpan={2} className="kb-growth__empty">
                No tagged entries
              </td>
            </tr>
          )}
          {topTags.slice(0, TOP_TAGS_LIMIT).map((t) => (
            <tr key={t.tag}>
              <td>{t.tag}</td>
              <td className="num">{t.count.toLocaleString()}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  );
};

/* ------------------------------------------------------------------ */
/* Grid                                                                 */
/* ------------------------------------------------------------------ */

export type DashboardProps = {
  taskVolume: { total: number; delta: number };
  successRate: { rate: number };
  kbGrowth: KbGrowthData;
};

export const DashboardWidgets: React.FC<DashboardProps> = ({
  taskVolume,
  successRate,
  kbGrowth,
}) => (
  <div className="dashboard-grid">
    <TaskVolumeWidget {...taskVolume} />
    <SuccessRateWidget {...successRate} />
    <KbGrowthWidget data={kbGrowth} />
  </div>
);

export default DashboardWidgets;