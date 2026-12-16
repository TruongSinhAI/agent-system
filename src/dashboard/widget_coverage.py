```tsx
// KBCoverageWidget.tsx
// Dashboard widget: "KB Coverage"
//
// Renders:
//   1. Total knowledge-base entries
//   2. Top 5 task_types by seen_count
//   3. Ranked list of the 10 most-executed task_types with zero knowledge entries
//   4. Per-row action `kb seed <task_type>` that opens a first-entry template

import React, { useMemo, useState } from "react";

// ---------------------------------------------------------------- types

export interface TaskTypeStat {
  task_type: string;
  seen_count: number;
  kb_entries: number;
}

export interface KBCoverageProps {
  stats: TaskTypeStat[];
  /** Optional override for the template body used by `kb seed`. */
  seedTemplate?: (taskType: string) => string;
  /** Invoked after the seed template is opened/confirmed. */
  onSeed?: (taskType: string, template: string) => void;
}

interface SeedRequest {
  taskType: string;
  template: string;
}

// ---------------------------------------------------------------- helpers

export const defaultSeedTemplate = (taskType: string): string =>
  [
    `# ${taskType}`,
    "",
    "## When to use",
    "",
    "_Describe the situation in which this task_type is chosen._",
    "",
    "## Inputs",
    "",
    "- `param`: description",
    "",
    "## Procedure",
    "",
    "1. Step one",
    "2. Step two",
    "",
    "## Failure modes",
    "",
    "- Symptom -> remedy",
    "",
    "## Examples",
    "",
    "```",
    "_paste a real execution trace here_",
    "```",
    "",
  ].join("\n");

/** Total entries across every task_type. */
export const totalEntries = (stats: TaskTypeStat[]): number =>
  stats.reduce((sum, s) => sum + s.kb_entries, 0);

/** Top N task_types ordered by seen_count (descending), ties broken alphabetically. */
export const topBySeenCount = (stats: TaskTypeStat[], n = 5): TaskTypeStat[] =>
  [...stats]
    .sort((a, b) => b.seen_count - a.seen_count || a.task_type.localeCompare(b.task_type))
    .slice(0, n);

/**
 * Task types with zero knowledge entries, ranked by how often they were
 * executed (seen_count descending). These are the highest-value seeding
 * targets: high demand, no coverage.
 */
export const uncoveredByExecution = (stats: TaskTypeStat[], n = 10): TaskTypeStat[] =>
  stats
    .filter((s) => s.kb_entries === 0)
    .sort((a, b) => b.seen_count - a.seen_count || a.task_type.localeCompare(b.task_type))
    .slice(0, n);

// ---------------------------------------------------------------- widget

const KBCoverageWidget: React.FC<KBCoverageProps> = ({
  stats,
  seedTemplate = defaultSeedTemplate,
  onSeed,
}) => {
  const [seed, setSeed] = useState<SeedRequest | null>(null);

  const total = useMemo(() => totalEntries(stats), [stats]);
  const topSeen = useMemo(() => topBySeenCount(stats, 5), [stats]);
  const uncovered = useMemo(() => uncoveredByExecution(stats, 10), [stats]);

  const maxSeen = topSeen.length ? topSeen[0].seen_count : 0;

  const openSeed = (taskType: string) => {
    const template = seedTemplate(taskType);
    setSeed({ taskType, template });
    onSeed?.(taskType, template);
  };

  return (
    <section className="widget widget--kb-coverage" aria-label="KB Coverage">
      <header className="widget__header">
        <h2>KB Coverage</h2>
        <span className="widget__total" data-testid="kb-total">
          {total.toLocaleString()} total entries
        </span>
      </header>

      {/* 1 + 2: top 5 task_types by seen_count */}
      <div className="widget__section" data-section="top-seen">
        <h3>Top 5 task_types by seen_count</h3>
        {topSeen.length === 0 ? (
          <p className="widget__empty">No task_type activity recorded.</p>
        ) : (
          <ol className="kb-list kb-list--seen">
            {topSeen.map((s) => (
              <li key={s.task_type} className="kb-list__row">
                <span className="kb-list__rank">{topSeen.indexOf(s) + 1}</span>
                <code className="kb-list__name">{s.task_type}</code>
                <span
                  className="kb-list__bar"
                  style={{ width: `${maxSeen ? (s.seen_count / maxSeen) * 100 : 0}%` }}
                  aria-hidden="true"
                />
                <span className="kb-list__metric" title="seen_count">
                  {s.seen_count.toLocaleString()} seen
                </span>
                <span className="kb-list__metric" title="knowledge entries">
                  {s.kb_entries.toLocaleString()} kb
                </span>
              </li>
            ))}
          </ol>
        )}
      </div>

      {/* 3: ranked uncovered task_types */}
      <div className="widget__section" data-section="uncovered">
        <h3>Most-executed task_types with zero knowledge entries</h3>
        {uncovered.length === 0 ? (
          <p className="widget__empty">Every executed task_type has at least one entry.</p>
        ) : (
          <table className="kb-table">
            <thead>
              <tr>
                <th scope="col">#</th>
                <th scope="col">task_type</th>
                <th scope="col">seen_count</th>
                <th scope="col">kb_entries</th>
                <th scope="col" className="kb-table__actions">
                  Action
                </th>
              </tr>
            </thead>
            <tbody>
              {uncovered.map((s, i) => (
                <tr key={s.task_type} data-task-type={s.task_type}>
                  <td>{i + 1}</td>
                  <td>
                    <code>{s.task_type}</code>
                  </td>
                  <td>{s.seen_count.toLocaleString()}</td>
                  <td>0</td>
                  <td className="kb-table__actions">
                    <button
                      type="button"
                      className="kb-action"
                      aria-label={`kb seed ${s.task_type}`}
                      onClick={() => openSeed(s.task_type)}
                    >
                      kb seed {s.task_type}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {/* 4: seed template drawer */}
      {seed && (
        <div className="kb-seed" role="dialog" aria-label={`Seed template for ${seed.taskType}`}>
          <div className="kb-seed__header">
            <h3>First entry template — {seed.taskType}</h3>
            <button type="button" onClick={() => setSeed(null)} aria-label="Close seed template">
              ×
            </button>
          </div>
          <textarea
            className="kb-seed__body"
            defaultValue={seed.template}
            rows={18}
            spellCheck={false}
            aria-label={`Markdown template for ${seed.taskType}`}
          />
          <div className="kb-seed__footer">
            <code>kb seed {seed.taskType}</code>
            <button type="button" onClick={() => setSeed(null)}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </section>
  );
};

export default KBCoverageWidget;
```