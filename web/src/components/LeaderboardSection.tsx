import { useId, useMemo, useState } from 'react'
import { leaderboardEntries } from '../data/leaderboard'
import { ACTIVE_VERSION } from '../data/activeResults'
import type { ActiveResults } from '../data/activeResults'
import { useActiveResults } from '../data/ActiveResultsProvider'
import { modelCost } from '../data/modelCosts'
import { getActivePsychometrics } from '../data/psychometrics'
import type { ModelPsychometrics } from '../data/psychometrics'
import type { BenchVersion, Lang, LeaderboardEntry, TrackFilter } from '../types'
import { LeaderboardTable } from './LeaderboardTable'
import { ParetoScatterChart } from './ParetoScatterChart'

export type ScatterXAxis = 'time' | 'tokens' | 'depth' | 'cost'
export type AxisScale = 'log' | 'linear'
export type WilsonCi = { low: number; high: number; halfWidth: number }
export type ScoredEntry = {
  entry: LeaderboardEntry
  score: number
  passed: number
  total: number
  ci: WilsonCi | null
  psychometrics: ModelPsychometrics | null
  cost: ReturnType<typeof modelCost>
}

export function wilsonCi95(passed: number, total: number): WilsonCi | null {
  if (total <= 0) return null
  const z = 1.959963984540054
  const z2 = z * z
  const p = Math.max(0, Math.min(1, passed / total))
  const denom = 1 + z2 / total
  const center = (p + z2 / (2 * total)) / denom
  const margin = (z * Math.sqrt((p * (1 - p) + z2 / (4 * total)) / total)) / denom
  return {
    low: Math.max(0, Math.round((center - margin) * 1000) / 10),
    high: Math.min(100, Math.round((center + margin) * 1000) / 10),
    halfWidth: Math.round(margin * 1000) / 10,
  }
}

export interface LeaderboardInteraction {
  activeId: string | null
  selectedId: string | null
  onSelectId: (id: string) => void
  onHoverId: (id: string | null) => void
  onFocusId: (id: string | null) => void
}

interface Filters {
  version: BenchVersion
  trackFilter: TrackFilter
}

function activeScore(entry: LeaderboardEntry, trackFilter: TrackFilter) {
  if (trackFilter !== 'all') return entry.tracks[trackFilter].pct
  return entry.scoreFull
}

function activeCounts(entry: LeaderboardEntry, trackFilter: TrackFilter): { passed: number; total: number } {
  if (trackFilter !== 'all') {
    const t = entry.tracks[trackFilter]
    return { passed: t.passed, total: t.total }
  }
  const total = entry.tracks.B.total + entry.tracks.C.total + entry.tracks.A2.total
  if (total > 0) {
    return { passed: entry.tracks.B.passed + entry.tracks.C.passed + entry.tracks.A2.passed, total }
  }
  return { passed: Math.round((entry.scoreFull / 100) * entry.tasksEvaluated), total: entry.tasksEvaluated }
}

function visibleEntries({ version, trackFilter }: Filters, roster: LeaderboardEntry[], results: ActiveResults): ScoredEntry[] {
  return roster.flatMap((entry) => {
    if (entry.version !== version || entry.family === 'reference') return []
    const score = activeScore(entry, trackFilter)
    if (score === null) return []
    const { passed, total } = activeCounts(entry, trackFilter)
    const active = version === ACTIVE_VERSION
    const usage = active ? results.models[entry.activeRunKey ?? entry.model]?.usage[trackFilter] : undefined
    const price = active ? results.prices?.[entry.model] : undefined
    const psychometrics = active && trackFilter === 'all' ? getActivePsychometrics(results.psychometrics, entry.model, entry.effort) : null
    return [{ entry, score, passed, total, ci: wilsonCi95(passed, total), psychometrics, cost: modelCost(entry.model, version, trackFilter, usage, price) }]
  }).sort((a, b) => b.score - a.score || a.entry.avgSolveSeconds - b.entry.avgSolveSeconds)
}

export function SegmentedControl<T extends string>({
  label,
  options,
  value,
  onChange,
  compact = false,
}: {
  label: string
  options: ReadonlyArray<{ value: T; label: string }>
  value: T
  onChange: (value: T) => void
  compact?: boolean
}) {
  return (
    <div
      role="group"
      aria-label={label}
      className={`inline-flex items-center rounded-full border border-border bg-secondary p-0.5 ${
        compact ? 'h-7 text-[11px]' : 'h-8.5 text-xs'
      }`}
    >
      {options.map((option) => {
        const active = value === option.value
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(option.value)}
            className={`inline-flex h-full cursor-pointer items-center justify-center whitespace-nowrap rounded-full outline-none transition-all focus-visible:ring-2 focus-visible:ring-ring ${
              compact ? 'px-2.5' : 'px-3'
            } ${
              active
                ? 'bg-card font-medium text-foreground shadow-[0_1px_3px_rgba(18,32,56,0.1)] dark:bg-[#272f42] dark:text-white dark:shadow-none'
                : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            {option.label}
          </button>
        )
      })}
    </div>
  )
}

export function LeaderboardSection({ lang }: { lang: Lang }) {
  const zh = lang === 'zh'
  const headingId = useId()
  const results = useActiveResults()
  const { models } = results
  const roster = useMemo(() => leaderboardEntries(models), [models])
  const [filters, setFilters] = useState<Filters>({
    version: ACTIVE_VERSION,
    trackFilter: 'all',
  })
  const [xAxis, setXAxis] = useState<ScatterXAxis>('time')
  const [xScale, setXScale] = useState<AxisScale>('log')
  const [yScale, setYScale] = useState<AxisScale>('log')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [hoveredId, setHoveredId] = useState<string | null>(null)
  const [focusedId, setFocusedId] = useState<string | null>(null)

  const entries = visibleEntries(filters, roster, results)
  const { version, trackFilter } = filters
  const taskCount = version === ACTIVE_VERSION ? 48 : 78
  const cohortAudit = results.psychometrics ?? null
  const scaleOptions = [
    { value: 'log', label: zh ? '对数' : 'Log' },
    { value: 'linear', label: zh ? '线性' : 'Linear' },
  ] as const

  function updateFilters(patch: Partial<Filters>) {
    const next = { ...filters, ...patch }
    setFilters(next)
    setHoveredId(null)
    setFocusedId(null)
    if (selectedId !== null && !visibleEntries(next, roster, results).some(({ entry }) => entry.id === selectedId)) {
      setSelectedId(null)
    }
  }

  const interaction: LeaderboardInteraction = {
    activeId: hoveredId ?? focusedId ?? selectedId,
    selectedId,
    onSelectId: (id) => setSelectedId((previous) => (previous === id ? null : id)),
    onHoverId: setHoveredId,
    onFocusId: setFocusedId,
  }

  return (
    <div role="region" aria-labelledby={headingId} className="space-y-5 font-sans text-foreground">
      <div className="space-y-1.5">
        <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-2">
          <h2 id={headingId} className="font-display text-2xl font-semibold tracking-[-0.025em] sm:text-[28px]">
            {zh ? '上期榜单' : 'Previous results'}
          </h2>
          <span className="font-mono text-xs tabular-nums text-muted-foreground">
            <span className="text-foreground">{taskCount} {zh ? '题' : 'tasks'}</span>
            {' · '}v2027.02.0 · k=1
          </span>
        </div>
        <p className="text-xs leading-relaxed text-muted-foreground">
          {version === ACTIVE_VERSION && trackFilter === 'all' && cohortAudit
            ? zh
              ? `上期共 ${cohortAudit.models} 组配置。前 ${cohortAudit.topTieCount} 组与第一名的差异未达显著水平（配对 McNemar 检验）。每组仅测一轮。`
              : `Among ${cohortAudit.models} configurations, the first ${cohortAudit.topTieCount} did not differ significantly from the leader on a paired McNemar test. One trial per task.`
            : (zh ? '按上一期冻结的题目和判分规则展示。' : 'Uses the tasks and scoring rules of the previous snapshot.')}
        </p>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex min-w-0 flex-wrap items-center gap-2.5">
          <SegmentedControl<BenchVersion>
            label={zh ? '榜单范围' : 'Split'}
            options={[
              { value: ACTIVE_VERSION, label: zh ? '主榜 (48)' : 'Active (48)' },
              { value: 'v2027.02.0', label: zh ? '全量 (78)' : 'Full (78)' },
            ]}
            value={version}
            onChange={(nextVersion) => updateFilters({ version: nextVersion })}
          />
          <div className="max-w-full overflow-x-auto rounded-full">
            <SegmentedControl<TrackFilter>
              label={zh ? '赛道' : 'Track'}
              options={[
                { value: 'all', label: zh ? '全部' : 'All' },
                { value: 'B', label: 'Track B (0-1)' },
                { value: 'C', label: 'Track C (1-99)' },
                { value: 'A2', label: 'Track A (99-100)' },
              ]}
              value={trackFilter}
              onChange={(nextTrack) => updateFilters({ trackFilter: nextTrack })}
            />
          </div>
        </div>
        <div className="ml-auto flex flex-wrap items-center justify-end gap-x-3 gap-y-2 text-xs text-muted-foreground">
          <div className="inline-flex items-center gap-1.5">
            <span aria-hidden="true">{zh ? '横轴' : 'X'}</span>
            <SegmentedControl
              label={zh ? '横轴刻度' : 'X-axis scale'}
              options={scaleOptions}
              value={xScale}
              onChange={setXScale}
              compact
            />
          </div>
          <div className="inline-flex items-center gap-1.5">
            <span aria-hidden="true">{zh ? '纵轴' : 'Y'}</span>
            <SegmentedControl
              label={zh ? '纵轴刻度' : 'Y-axis scale'}
              options={scaleOptions}
              value={yScale}
              onChange={setYScale}
              compact
            />
          </div>
        </div>
      </div>

      <ParetoScatterChart
        {...interaction}
        entries={entries}
        lang={lang}
        xAxis={xAxis}
        xScale={xScale}
        yScale={yScale}
        onXAxisChange={setXAxis}
      />
      <LeaderboardTable {...interaction} entries={entries} lang={lang} />
    </div>
  )
}
