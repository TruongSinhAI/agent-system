import React, { useMemo } from "react";

/**
 * Dashboard widgets.
 *
 * Cards rendered side by side in the dashboard grid:
 *   1. Task Volume      (existing)
 *   2. Success Rate     (existing)
 *   3. KB Growth        (new)
 *   4. Learning         (new — dual-series 30-day chart)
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

export type LearningPoint = {
  date: string;
  /** Entries added that day (the cumulative series is derived from these). */
  entries: number;
  /** Retrievals actually used / total retrievals, 0-100. */
  hitRate: number;
};

export type LearningData = {
  /** Per-day entries + hit rate, oldest -> newest, length 30. */
  series: LearningPoint[];
  /** Total KB entries over the window. */
  totalEntries: number;
  /** Share of retrievals whose result was actually reused, 0-100. */
  reuseRate: number;
  /** Most frequent retrieval signature in the window. */
  topPattern: string;
};

const SPARKLINE_DAYS = 30;
const TOP_TAGS_LIMIT = 10;
const LEARNING_DAYS = 30;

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
