import { useId, useMemo, useState } from 'react'
import {
  CAPABILITY_AXES,
  capabilityData,
} from '../data/capabilityProfiles'
import type { DisplayedCapabilityProfile } from '../data/activeResults'
import { useActiveResults } from '../data/ActiveResultsProvider'
import type {
  CapabilityAxisId,
  Lang,
  SliceBoardId,
} from '../types'

const MONO = 'font-mono tabular-nums'

function SegmentedTabs<T extends string>({
  label,
  options,
  value,
  onChange,
}: {
  label: string
  options: ReadonlyArray<{ value: T; label: string }>
  value: T
  onChange: (next: T) => void
}) {
  return (
    <div
      role="group"
      aria-label={label}
      className="inline-flex h-8.5 items-center rounded-full border border-border bg-secondary p-0.5 text-xs"
    >
      {options.map((opt) => {
        const active = value === opt.value
        return (
          <button
            key={opt.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(opt.value)}
            className={`inline-flex h-full cursor-pointer items-center justify-center whitespace-nowrap rounded-full px-3 outline-none transition-all focus-visible:ring-2 focus-visible:ring-ring ${
              active
                ? 'bg-card font-medium text-foreground shadow-[0_1px_3px_rgba(18,32,56,0.1)] dark:bg-[#272f42] dark:text-white dark:shadow-none'
                : 'text-muted-foreground hover:text-foreground'
            }`}
          >
            {opt.label}
          </button>
        )
      })}
    </div>
  )
}

function RadarChart({
  profiles,
  activeId,
  hoveredAxis,
  onHoverAxis,
  onSelectModel,
  lang,
}: {
  profiles: readonly DisplayedCapabilityProfile[]
  activeId: string
  hoveredAxis: CapabilityAxisId | null
  onHoverAxis: (axis: CapabilityAxisId | null) => void
  onSelectModel: (id: string) => void
  lang: Lang
}) {
  const zh = lang === 'zh'
  const cx = 220
  const cy = 152
  const maxR = 94
  const levels = [25, 50, 75, 100]

  const angleFor = (idx: number) => -Math.PI / 2 + (idx * 2 * Math.PI) / CAPABILITY_AXES.length

  const pointAt = (idx: number, pct: number) => {
    const a = angleFor(idx)
    const r = (Math.max(0, Math.min(100, pct)) / 100) * maxR
    return { x: cx + r * Math.cos(a), y: cy + r * Math.sin(a) }
  }

  const polygonPoints = (values: number[]) =>
    values
      .map((val, idx) => {
        const p = pointAt(idx, val)
        return `${p.x.toFixed(1)},${p.y.toFixed(1)}`
      })
      .join(' ')

  return (
    <div className="flex flex-col items-center justify-center">
      <svg
        viewBox="0 0 440 304"
        className="w-full max-w-[360px] select-none"
        role="img"
        aria-label={zh ? '五维工程能力雷达图' : 'Five-axis capability radar chart'}
      >
        {levels.map((lvl) => (
          <polygon
            key={lvl}
            points={polygonPoints(CAPABILITY_AXES.map(() => lvl))}
            fill="none"
            stroke="var(--border)"
            strokeWidth={lvl === 100 ? 1.1 : 0.8}
            strokeDasharray={lvl === 50 ? '3 3' : undefined}
          />
        ))}

        {CAPABILITY_AXES.map((axis, idx) => {
          const outer = pointAt(idx, 100)
          const isHot = hoveredAxis === axis.id
          return (
            <line
              key={axis.id}
              x1={cx}
              y1={cy}
              x2={outer.x}
              y2={outer.y}
              stroke={isHot ? 'var(--foreground)' : 'var(--border)'}
              strokeWidth={isHot ? 1.3 : 0.85}
              opacity={isHot ? 0.65 : 1}
            />
          )
        })}

        {[50, 100].map((lvl) => {
          const p = pointAt(0, lvl)
          return (
            <text
              key={lvl}
              x={p.x + 4}
              y={p.y + 3}
              className="fill-muted-foreground font-mono text-[9px]"
            >
              {lvl}
            </text>
          )
        })}

        {[...profiles]
          .sort((a, b) => Number(a.id === activeId) - Number(b.id === activeId))
          .map((profile) => {
            const isActive = profile.id === activeId
            const vals = CAPABILITY_AXES.map((ax) => profile.axes[ax.id].score)
            const complete = vals.every(value => value !== null)
            const path = vals.map((value, index) => {
              if (value === null) return ''
              const point = pointAt(index, value)
              const command = index === 0 || vals[index - 1] === null ? 'M' : 'L'
              return `${command}${point.x},${point.y}`
            }).join(' ')
            return (
              <g
                key={profile.id}
                onClick={() => onSelectModel(profile.id)}
                className="cursor-pointer"
              >
                <path
                  d={complete ? `${path} Z` : path}
                  fill={complete ? profile.accentCss : 'none'}
                  fillOpacity={isActive ? 0.16 : 0.04}
                  stroke={profile.accentCss}
                  strokeWidth={isActive ? 2.2 : 1.3}
                  strokeDasharray={profile.dashed ? '5 3' : undefined}
                  strokeLinejoin="round"
                  opacity={isActive ? 1 : 0.55}
                />
                {(isActive || !complete) &&
                  vals.map((val, idx) => {
                    if (val === null) return null
                    const p = pointAt(idx, val)
                    const isHot = hoveredAxis === CAPABILITY_AXES[idx].id
                    return (
                      <circle
                        key={CAPABILITY_AXES[idx].id}
                        cx={p.x}
                        cy={p.y}
                        r={isHot ? 4.5 : 3.2}
                        fill={profile.accentCss}
                        stroke="var(--card)"
                        strokeWidth={1.5}
                      />
                    )
                  })}
              </g>
            )
          })}

        {CAPABILITY_AXES.map((axis, idx) => {
          const a = angleFor(idx)
          const labelR = maxR + 20
          const lx = cx + labelR * Math.cos(a)
          const ly = cy + labelR * Math.sin(a)
          const anchor =
            Math.abs(Math.cos(a)) < 0.2
              ? 'middle'
              : Math.cos(a) > 0
                ? 'start'
                : 'end'
          const dy = idx === 0 ? -2 : idx === 2 || idx === 3 ? 9 : 4
          const isHot = hoveredAxis === axis.id
          return (
            <text
              key={axis.id}
              x={lx}
              y={ly + dy}
              textAnchor={anchor}
              onMouseEnter={() => onHoverAxis(axis.id)}
              onMouseLeave={() => onHoverAxis(null)}
              className={`cursor-default text-[11px] transition-colors ${
                isHot
                  ? 'fill-foreground font-medium'
                  : 'fill-muted-foreground'
              }`}
            >
              {zh ? axis.shortZh : axis.shortEn}
            </text>
          )
        })}
      </svg>
    </div>
  )
}

export function CapabilityProfileSection({ lang }: { lang: Lang }) {
  const zh = lang === 'zh'
  const headingId = useId()
  const [view, setView] = useState<'profile' | 'slices'>('profile')
  const [selectedId, setSelectedId] = useState<string>('astra-v2027.02.0-active')
  const [hoveredAxis, setHoveredAxis] = useState<CapabilityAxisId | null>(null)
  const [sliceBoardId, setSliceBoardId] = useState<SliceBoardId>('language')

  const results = useActiveResults()
  const { profiles: datasetProfiles, sliceBoards } = useMemo(() => capabilityData(results), [results])
  const activeProfile =
    datasetProfiles.find((p) => p.id === selectedId) ?? datasetProfiles[0]
  const activeSliceBoard =
    sliceBoards.find((b) => b.id === sliceBoardId) ?? sliceBoards[0]

  const cm = activeProfile.comprehensionMatrix
  const sf = activeProfile.survivalFunnel
  const survConcPct = sf.functional > 0 ? Math.round((sf.concurrent / sf.functional) * 100) : 0
  const survCrashPct = sf.functional > 0 ? Math.round((sf.crashRecovery / sf.functional) * 100) : 0
  const survJointPct = sf.functional > 0 ? Math.round((sf.joint / sf.functional) * 100) : 0

  return (
    <div role="region" aria-labelledby={headingId} className="space-y-5 font-sans text-foreground">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 id={headingId} className="font-display text-2xl font-semibold tracking-[-0.025em] sm:text-[28px]">
          {zh ? '上期能力分析' : 'Previous snapshot · Breakdown'}
        </h2>
        <div className="flex flex-wrap items-center gap-2">
          <SegmentedTabs<'profile' | 'slices'>
            label={zh ? '视图切换' : 'Breakdown view'}
            options={[
              { value: 'profile', label: zh ? '五维画像' : 'Capabilities' },
              { value: 'slices', label: zh ? '切片子榜' : 'Slices' },
            ]}
            value={view}
            onChange={setView}
          />
          {view === 'slices' && (
            <SegmentedTabs<SliceBoardId>
              label={zh ? '切片分组' : 'Slice category'}
              options={sliceBoards.map((b) => ({
                value: b.id,
                label: zh ? b.labelZh : b.labelEn,
              }))}
              value={sliceBoardId}
              onChange={setSliceBoardId}
            />
          )}
        </div>
      </div>

      {view === 'profile' ? (
        <div className="ds-card overflow-hidden">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-5 py-3 sm:px-6">
            <div className="flex flex-wrap items-center gap-1">
              {datasetProfiles.map((p) => {
                const isSelected = p.id === activeProfile.id
                return (
                  <button
                    key={p.id}
                    type="button"
                      aria-pressed={isSelected}
                    onClick={() => setSelectedId(p.id)}
                    className={`inline-flex cursor-pointer items-center gap-2 rounded-full px-3 py-1.5 text-xs transition-colors ${
                      isSelected
                        ? 'bg-secondary font-medium text-foreground'
                        : 'text-muted-foreground hover:bg-secondary/50 hover:text-foreground'
                    }`}
                  >
                    <span
                      aria-hidden="true"
                      className="size-2 shrink-0 rounded-full"
                      style={{ backgroundColor: p.accentCss }}
                    />
                    <span className={MONO}>{p.model}</span>
                    <span className={`${MONO} opacity-75`}>{p.overallPct.toFixed(1)}%</span>
                  </button>
                )
              })}
            </div>
            <span className={`${MONO} text-xs text-muted-foreground`}>
              {activeProfile.overallPassed}/{activeProfile.overallTotal} · {activeProfile.effort}
            </span>
          </div>

          <div className="grid grid-cols-1 gap-8 p-5 sm:p-6 lg:grid-cols-[350px_minmax(0,1fr)] lg:items-center">
            <RadarChart
              profiles={datasetProfiles}
              activeId={activeProfile.id}
              hoveredAxis={hoveredAxis}
              onHoverAxis={setHoveredAxis}
              onSelectModel={setSelectedId}
              lang={lang}
            />

            <ul className="divide-y divide-border/70">
              {CAPABILITY_AXES.map((axis) => {
                const metric = activeProfile.axes[axis.id]
                const isHot = hoveredAxis === axis.id
                const showEvidence = metric.score === null || axis.id === 'reliability' || axis.id === 'efficiency'
                return (
                  <li
                    key={axis.id}
                    onMouseEnter={() => setHoveredAxis(axis.id)}
                    onMouseLeave={() => setHoveredAxis(null)}
                    className={`py-3 transition-colors first:pt-0 last:pb-0 ${
                      isHot ? 'opacity-100' : ''
                    }`}
                  >
                    <div className="flex items-baseline justify-between gap-3">
                      <span className={`text-[13px] font-medium transition-colors ${isHot ? 'text-[var(--brand)]' : 'text-foreground'}`}>
                        {zh ? axis.labelZh : axis.labelEn}
                      </span>
                      <span className={`${MONO} text-xs font-medium text-foreground`}>
                        {metric.score ?? (zh ? '实测值' : 'Measured')}
                      </span>
                    </div>
                    {showEvidence && (
                      <p className="mt-1 text-xs text-muted-foreground" title={zh ? axis.formulaZh : axis.formulaEn}>
                        {zh ? metric.rawZh : metric.rawEn}
                      </p>
                    )}
                    <div className="mt-2 space-y-1">
                      {datasetProfiles.map((p) => {
                        const val = p.axes[axis.id].score
                        const isSel = p.id === activeProfile.id
                        return (
                          <div key={p.id} className="flex items-center gap-2">
                            <span
                              className={`${MONO} w-28 shrink-0 truncate text-[10px] ${
                                isSel ? 'text-foreground' : 'text-muted-foreground/75'
                              }`}
                            >
                              {p.model}
                            </span>
                            {val === null ? <div className="flex-1" /> : (
                              <div className="relative h-1.5 flex-1 overflow-hidden rounded-full bg-secondary">
                                <span
                                  className="absolute inset-y-0 left-0 rounded-full transition-all"
                                  style={{
                                    width: `${Math.max(2, Math.min(100, val))}%`,
                                    backgroundColor: p.accentCss,
                                    opacity: isSel ? 1 : 0.35,
                                  }}
                                />
                              </div>
                            )}
                            <span
                              className={`${MONO} w-6 shrink-0 text-right text-[10px] ${
                                isSel ? 'text-foreground' : 'text-muted-foreground'
                              }`}
                            >
                              {val ?? '—'}
                            </span>
                          </div>
                        )
                      })}
                    </div>
                  </li>
                )
              })}
            </ul>
          </div>

          <div className="grid grid-cols-1 divide-y divide-border border-t border-border md:grid-cols-2 md:divide-x md:divide-y-0">
            <div className="p-5 sm:p-6">
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-xs font-medium text-foreground">
                  Track A · A1 × A2
                </h3>
                <span className={`${MONO} text-[11px] text-muted-foreground`}>{cm.total}</span>
              </div>
              <dl className="mt-4 grid grid-cols-2 gap-x-6 gap-y-4">
                <div>
                  <dt className="font-mono text-[11px] text-muted-foreground">A1 ∧ A2</dt>
                  <dd className={`${MONO} mt-1 text-xl font-medium text-pass`}>{cm.groundedRepair}</dd>
                </div>
                <div>
                  <dt className="font-mono text-[11px] text-muted-foreground">A1 ∧ ¬A2</dt>
                  <dd className={`${MONO} mt-1 text-xl font-medium text-foreground`}>{cm.armchairGap}</dd>
                </div>
                <div>
                  <dt className="font-mono text-[11px] text-muted-foreground">¬A1 ∧ A2</dt>
                  <dd className={`${MONO} mt-1 text-xl font-medium text-[var(--warn)]`}>{cm.luckyPatch}</dd>
                </div>
                <div>
                  <dt className="font-mono text-[11px] text-muted-foreground">¬A1 ∧ ¬A2</dt>
                  <dd className={`${MONO} mt-1 text-xl font-medium text-fail`}>{cm.blindSpot}</dd>
                </div>
              </dl>
              {!!activeProfile.inconclusiveA2 && (
                <p className="mt-3 text-xs text-muted-foreground">
                  {zh ? `${activeProfile.inconclusiveA2} 项 A2 无结论` : `${activeProfile.inconclusiveA2} inconclusive A2 item(s)`}
                </p>
              )}
            </div>

            <div className="p-5 sm:p-6">
              <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-xs font-medium text-foreground">
                  {zh ? 'Track C · 留存漏斗' : 'Track C · Retention'}
                </h3>
                <span className={`${MONO} text-[11px] text-muted-foreground`}>{sf.total}</span>
              </div>
              <dl className="mt-3 space-y-2.5 text-xs">
                {[
                  {
                    label: 'functional',
                    pct: Math.round((sf.functional / sf.total) * 100),
                    sub: `${sf.functional}/${sf.total}`,
                  },
                  {
                    label: 'concurrent',
                    pct: survConcPct,
                    sub: `${sf.concurrent}/${sf.functional} (${survConcPct}%)`,
                  },
                  {
                    label: 'crash_recovery',
                    pct: survCrashPct,
                    sub: `${sf.crashRecovery}/${sf.functional} (${survCrashPct}%)`,
                  },
                  {
                    label: 'joint',
                    pct: survJointPct,
                    sub: `${sf.joint}/${sf.functional} (${survJointPct}%)`,
                  },
                ].map((step) => (
                  <div key={step.label}>
                    <div className="flex items-baseline justify-between gap-2">
                      <dt className="font-mono text-muted-foreground">{step.label}</dt>
                      <dd className={`${MONO} text-foreground`}>{step.sub}</dd>
                    </div>
                    <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-secondary">
                      <span
                        className="block h-full rounded-full"
                        style={{
                          width: `${Math.max(4, step.pct)}%`,
                          backgroundColor: activeProfile.accentCss,
                        }}
                      />
                    </div>
                  </div>
                ))}
              </dl>
            </div>
          </div>
        </div>
      ) : (
        <div className="ds-card overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-border bg-secondary/45 text-[11px] font-medium text-muted-foreground">
                <th className="px-5 py-3">{zh ? '分组' : 'Slice'}</th>
                <th className={`${MONO} px-3 py-3 text-right`}>{zh ? '题量' : 'Tasks'}</th>
                {activeSliceBoard.models.map((m) => (
                  <th key={m.id} className="px-3 py-3 sm:px-4">
                    <span className="inline-flex items-center gap-1.5 font-mono text-foreground">
                      <span
                        aria-hidden="true"
                        className="size-2 rounded-full"
                        style={{ backgroundColor: m.accentCss }}
                      />
                      {m.label}
                    </span>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {activeSliceBoard.rows.map((row) => {
                const maxPct = Math.max(
                  ...activeSliceBoard.models.map((m) => row.scores[m.id]?.pct ?? -1),
                )
                return (
                  <tr key={row.key} className="transition-colors hover:bg-secondary/30">
                    <td className="px-5 py-3.5 font-medium text-foreground">
                      {zh ? row.labelZh : row.labelEn}
                    </td>
                    <td className={`${MONO} px-3 py-3.5 text-right text-muted-foreground`}>
                      {row.taskCount}
                    </td>
                    {activeSliceBoard.models.map((m) => {
                      const cell = row.scores[m.id]
                      if (!cell) {
                        return <td key={m.id} className="min-w-[132px] px-3 py-3.5 text-muted-foreground sm:px-4">{zh ? '未评测' : 'Not evaluated'}</td>
                      }
                      const isBest = cell.pct === maxPct && maxPct > 0
                      return (
                        <td key={m.id} className="min-w-[132px] px-3 py-3.5 sm:px-4">
                          <div className="flex items-baseline justify-between gap-2">
                            <span
                              className={`${MONO} ${
                                isBest ? 'font-medium text-foreground' : 'text-muted-foreground'
                              }`}
                            >
                              {cell.pct.toFixed(1)}%
                            </span>
                            <span className={`${MONO} text-[11px] text-muted-foreground`}>
                              {cell.passed}/{cell.total}
                            </span>
                          </div>
                          <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-secondary">
                            <span
                              className="block h-full rounded-full"
                              style={{
                                width: `${Math.max(2, cell.pct)}%`,
                                backgroundColor: m.accentCss,
                                opacity: isBest ? 1 : 0.55,
                              }}
                            />
                          </div>
                        </td>
                      )
                    })}
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
