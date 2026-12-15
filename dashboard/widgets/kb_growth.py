import React, { useMemo } from "react";

/**
 * Dashboard widgets.
 *
 * Cards rendered side by side in the dashboard grid:
 *   1. Task Volume      (existing)
 *   2. Success Rate     (existing)
 *   3. KB Growth        (new)
 *   4. Learning         (new — dual-series 30-day chart)
 *   5. Knowledge Flywheel (new — four-panel flywheel + weekly digest job)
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

/* ------------------------------------------------------------------ */
/* Knowledge Flywheel types                                             */
/* ------------------------------------------------------------------ */

export type IntentStat = {
  intent: string;
  /** Requests routed to this intent in the window. */
  volume: number;
  /** Median end-to-end latency, milliseconds. */
  medianLatencyMs: number;
  /** Mean quality score, 0-1. */
  qualityScore: number;
};

export type NearMiss = {
  id: string;
  /** Query that failed to clear the promotion threshold. */
  query: string;
  /** Best retrieval score observed, 0-1. */
  score: number;
  /** How many times this near-miss has recurred. */
  recurrences: number;
  /** Suggested rule body, pre-filled for the promote action. */
  proposedRule: string;
};

export type FlywheelData = {
  /** Total KB entries. */
  entryCount: number;
  /** Growth over the last 7 days. */
  growth7d: number;
  /** Growth over the last 30 days. */
  growth30d: number;
  /** Daily entry counts for the sparkline, oldest -> newest. */
  sparkline: DailyCount[];
  /** Share of tasks whose KB lookup returned score > 0.7, 0-100. */
  retrievalHitRate: number;
  /** Top intents by volume, already truncated to 10. */
  topIntents: IntentStat[];
  /** Near-miss queue, highest score first. */
  nearMisses: NearMiss[];
};

export type DigestData = {
  /** Top 5 lessons by reuse count, most reused first. */
  topReuseLessons: { id: string; title: string; reuseCount: number }[];
  /** 3 slowest intents by median latency. */
  slowestIntents: { intent: string; medianLatencyMs: number }[];
  /** ISO week the digest covers. */
  weekOf: string;
};

const SPARKLINE_DAYS = 30;
const TOP_TAGS_LIMIT = 10;
const LEARNING_DAYS = 30;
const FLYWHEEL_INTENTS_LIMIT = 10;
const HIT_RATE_THRESHOLD = 0.7;
const DIGEST_LESSON_LIMIT = 5;
const DIGEST_INTENT_LIMIT = 3;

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
      area: `${line}L${width.toFixed(2)},${height}L0,${height}Z`,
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
    >
      <path className="sparkline__area" d={area} />
      <path className="sparkline__line" d={path} fill="none" />
    </svg>
  );
};

/* ------------------------------------------------------------------ */
/* KB Growth                                                            */
/* ------------------------------------------------------------------ */

type KbGrowthCardProps = { data: KbGrowthData };

const KbGrowthCard: React.FC<KbGrowthCardProps> = ({ data }) => {
  const total = data.sparkline.reduce((sum, p) => sum + p.count, 0);
  const covered = data.coveredTaskTypes.length;
  const coverage =
    data.todayTaskTypes.length > 0
      ? Math.round((covered / data.todayTaskTypes.length) * 100)
      : 0;

  return (
    <Card
      title="KB Growth"
      figure={`${total}`}
      caption={`+${total} entries in ${SPARKLINE_DAYS} days · ${coverage}% of today's task types covered`}
    >
      <Sparkline points={data.sparkline} />
      {data.topTags.length > 0 && (
        <ol className="dashboard-card__list">
          {data.topTags.slice(0, TOP_TAGS_LIMIT).map((t) => (
            <li key={t.tag}>
              <span className="dashboard-card__list-label">{t.tag}</span>
              <span className="dashboard-card__list-value">{t.count}</span>
            </li>
          ))}
        </ol>
      )}
    </Card>
  );
};

/*