```tsx
import { useCallback, useMemo, useState } from "react";

/**
 * Dashboard widget: "Efficiency Matrix"
 *
 * - Scatter plot: x = task_type, y = median latency (ms)
 * - Bubble size  = daily volume
 * - Bubble color = p95 latency
 * - Right-hand table: top 5 task types by total token cost
 * - Clicking a point filters the trace viewer to that task type's last 20 runs
 */

export interface TaskTypeMetrics {
  taskType: string;
  medianLatencyMs: number;
  p95LatencyMs: number;
  dailyVolume: number;
  totalTokenCost: number;
}

export interface TraceRun {
  traceId: string;
  taskType: string;
  startedAt: string;
  latencyMs: number;
}

export interface EfficiencyMatrixProps {
  metrics: TaskTypeMetrics[];
  runs: TraceRun[];
  onSelectTaskType?: (taskType: string, lastNRuns: TraceRun[]) => void;
  selectedTaskType?: string | null;
  width?: number;
  height?: number;
}

const PLOT_PADDING = { top: 24, right: 24, bottom: 64, left: 64 };
const MAX_BUBBLE_RADIUS = 22;
const MIN_BUBBLE_RADIUS = 5;
const TOP_N_TABLE = 5;
const TRACE_VIEWER_RUN_LIMIT = 20;

/** Map a p95 latency onto a cool→hot ramp. */
function latencyColor(p95: number, min: number, max: number): string {
  if (max === min) return "#3b82f6";
  const t = Math.min(1, Math.max(0, (p95 - min) / (max - min)));
  // Interpolate blue (#3b82f6) → amber (#f59e0b) → red (#ef4444)
  const stops: [number, [number, number, number]][] = [
    [0, [59, 130, 246]],
    [0.5, [245, 158, 11]],
    [1, [239, 68, 68]],
  ];
  let lower = stops[0];
  let upper = stops[stops.length - 1];
  for (let i = 0; i < stops.length - 1; i++) {
    if (t >= stops[i][0] && t <= stops[i + 1][0]) {
      lower = stops[i];
      upper = stops[i + 1];
      break;
    }
  }
  const span = upper[0] - lower[0] || 1;
  const k = (t - lower[0]) / span;
  const rgb = lower[1].map((c, i) => Math.round(c + (upper[1][i] - c) * k));
  return `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})`;
}

export function EfficiencyMatrix({
  metrics,
  runs,
  onSelectTaskType,
  selectedTaskType = null,
  width = 720,
  height = 380,
}: EfficiencyMatrixProps) {
  const [hovered, setHovered] = useState<string | null>(null);

  const sorted = useMemo(
    () => [...metrics].sort((a, b) => a.taskType.localeCompare(b.taskType)),
    [metrics
  ]);

  const topByCost = useMemo(
    () =>
      [...metrics]
        .sort((a, b) => b.totalTokenCost - a.totalTokenCost)
        .slice(0, TOP_N_TABLE),
    [metrics]
  );

  const yMax = useMemo(
    () => Math.max(1, ...sorted.map((m) => m.medianLatencyMs)) * 1.15,
    [sorted]
  );
  const p95Range = useMemo(() => {
    const vals = sorted.map((m) => m.p95LatencyMs);
    return [Math.min(...vals), Math.max(...vals)] as const;
  }, [sorted]);
  const maxVolume = useMemo(
    () => Math.max(1, ...sorted.map((m) => m.dailyVolume)),
    [sorted]
  );

  const plotW = width - PLOT_PADDING.left - PLOT_PADDING.right;
  const plotH = height - PLOT_PADDING.top - PLOT_PADDING.bottom;

  const xFor = useCallback(
    (i: number) =>
      PLOT_PADDING.left +
      (sorted.length === 1 ? plotW / 2 : (i / (sorted.length - 1)) * plotW),
    [sorted.length, plotW]
  );
  const yFor = useCallback(
    (ms: number) => PLOT_PADDING.top + plotH - (ms / yMax) * plotH,
    [plotH, yMax]
  );
  const rFor = useCallback(
    (vol: number) =>
      MIN_BUBBLE_RADIUS +
      (vol / maxVolume) * (MAX_BUBBLE_RADIUS - MIN_BUBBLE_RADIUS),
    [maxVolume]
  );

  const handleClick = useCallback(
    (taskType: string) => {
      const last20 = runs
        .filter((r) => r.taskType === taskType)
        .sort((a, b) => b.startedAt.localeCompare(a.startedAt))
        .slice(0, TRACE_VIEWER_RUN_LIMIT);
      onSelectTaskType?.(taskType, last20);
    },
    [runs, onSelectTaskType]
  );

  const yTicks = useMemo(
    () => [0, 0.25, 0.5, 0.75, 1].map((f) => Math.round(yMax * f)),
    [yMax]
  );

  return (
    <section
      className="efficiency-matrix"
      style={{ display: "flex", gap: 16, alignItems: "flex-start" }}
    >
      <svg
        role="img"
        aria-label="Efficiency Matrix: median latency by task type"
        width={width}
        height={height}
      >
        {/* y grid + axis */}
        {yTicks.map((t) => (
          <g key={t}>
            <line
              x1={PLOT_PADDING.left}
              x2={PLOT_PADDING.left + plotW}
              y1={yFor(t)}
              y2={yFor(t)}
              stroke="#e5e7eb"
              strokeDasharray="3 3"
            />
            <text
              x={PLOT_PADDING.left - 8}
              y={yFor(t) + 4}
              textAnchor="end"
              fontSize={10}
              fill="#6b7280"
            >
              {t}ms
            </text>
          </g>
        ))}

        {/* x axis labels */}
        {sorted.map((m, i) => (
          <text
            key={m.taskType}
            x={xFor(i)}
            y={PLOT_PADDING.top + plotH + 16}
            textAnchor="end"
            fontSize={10}
            fill="#6b7280"
            transform={`rotate(-35 ${xFor(i)} ${PLOT_PADDING.top + plotH + 16})`}
          >
            {m.taskType}
          </text>
        ))}

        {/* bubbles */}
        {sorted.map((m, i) => {
          const isActive = selectedTaskType === m.taskType;
          const isHover = hovered === m.taskType;
          return (
            <circle
              key={m.taskType}
              cx={xFor(i)}
              cy={yFor(m.medianLatencyMs)}
              r={rFor(m.dailyVolume)}
              fill={latency