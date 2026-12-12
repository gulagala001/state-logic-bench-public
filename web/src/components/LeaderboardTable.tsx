import { ChevronDown } from 'lucide-react'
import { Fragment, useId } from 'react'
import { TRACK_META } from '../data/i18n'
import { formatCost } from '../data/modelCosts'
import type { Lang, TrackId } from '../types'
import { FamilyDot, familyColor } from './Icons'
import type { LeaderboardInteraction, ScoredEntry } from './LeaderboardSection'

type LeaderboardTableProps = LeaderboardInteraction & {
  entries: readonly ScoredEntry[]
  lang: Lang
}

const tracks = ['B', 'C', 'A2'] as const satisfies readonly TrackId[]
const columns =
  'grid grid-cols-[1rem_minmax(0,1fr)_4.25rem_6.75rem] items-center gap-x-2 px-3 md:grid-cols-[1.5rem_minmax(0,1.4fr)_4.5rem_3.5rem_3.5rem_3.5rem_3.75rem_6.75rem_minmax(2rem,0.6fr)] md:gap-x-3 sm:px-5'
const mono = 'font-mono tabular-nums'

const copy = {
  en: {
    table: 'Leaderboard',
    model: 'Model',
    score: 'Score',
    time: 'Time',
    harness: 'Harness',
    effort: 'Effort',
    tokens: 'Tokens',
    cost: 'Est. cost',
    unavailable: 'Cost unavailable',
    empty: 'No entries in this view.',
  },
  zh: {
    table: '榜单',
    model: '模型',
    score: '总分',
    time: '耗时',
    harness: '框架',
    effort: '推理强度',
    tokens: 'Token',
    cost: '成本估算',
    unavailable: '暂无成本',
    empty: '暂无数据。',
  },
}

const clampPct = (pct: number) => Math.max(0, Math.min(100, pct))

function ScoreBar({ entry, score }: Pick<ScoredEntry, 'entry' | 'score'>) {
  return (
    <div className="relative h-2 overflow-hidden rounded-full bg-secondary">
      <span
        className="absolute inset-y-0 left-0 rounded-full"
        style={{ width: `${clampPct(score)}%`, backgroundColor: familyColor(entry.family) }}
      />
    </div>
  )
}

function EntryDetails({ entry, passed, total, ci, psychometrics, cost, lang }: Pick<ScoredEntry, 'entry' | 'passed' | 'total' | 'ci' | 'psychometrics' | 'cost'> & { lang: Lang }) {
  const text = copy[lang]
  const tokenBreakdown = lang === 'zh' ? entry.tokenBreakdownZh : entry.tokenBreakdown

  return (
    <div role="cell" aria-colspan={8} className="px-3 py-3.5 sm:px-5">
      <div className="flex flex-wrap items-center gap-x-6 gap-y-2 text-xs">
        {ci && (
          <div className="inline-flex items-baseline gap-2">
            <span className="text-muted-foreground">95% CI</span>
            <span className={`${mono} text-foreground`}>
              {passed}/{total} · {ci.low.toFixed(1)}%–{ci.high.toFixed(1)}% (±{ci.halfWidth.toFixed(1)} pp)
            </span>
          </div>
        )}
        {psychometrics && (
          <div className="inline-flex items-baseline gap-2">
            <span className="text-muted-foreground">{lang === 'zh' ? '配对 McNemar (vs #1)' : 'Paired vs #1'}</span>
            <span className={`${mono} text-foreground`}>
              {psychometrics.vsLeaderP === null
                ? (lang === 'zh' ? '榜首基线' : 'Leader')
                : `p=${psychometrics.vsLeaderP < 0.001 ? '<0.001' : psychometrics.vsLeaderP.toFixed(3)} (${psychometrics.vsLeaderPair?.[0]}:${psychometrics.vsLeaderPair?.[1]}${psychometrics.significantBelowLeader ? ', p<0.05' : lang === 'zh' ? ', 统计重叠' : ', tie'})`}
              {' · '}
              θ={psychometrics.raschTheta >= 0 ? `+${psychometrics.raschTheta.toFixed(2)}` : psychometrics.raschTheta.toFixed(2)}
            </span>
          </div>
        )}
        {tracks.map((track) => {
          const meta = TRACK_META[track]
          const { passed, total, pct } = entry.tracks[track]
          return (
            <div key={track} className="inline-flex items-baseline gap-2">
              <span className="text-muted-foreground">{meta.code}</span>
              <span className={`${mono} text-foreground`}>
                {passed}/{total} ({pct === null ? 'N/A' : `${pct}%`})
              </span>
            </div>
          )
        })}
        <div className="inline-flex items-baseline gap-2">
          <span className="text-muted-foreground">{text.harness}</span>
          <span className={`${mono} text-foreground`}>{entry.harness}</span>
        </div>
        <div className="inline-flex items-baseline gap-2 sm:hidden">
          <span className="text-muted-foreground">{text.effort}</span>
          <span className={mono}>{entry.effort}</span>
        </div>
        {entry.avgTokens != null && (
          <div className="inline-flex items-baseline gap-2">
            <span className="text-muted-foreground">{text.tokens}</span>
            <span className={`${mono} text-foreground`}>
              {(entry.avgTokens / 1000).toFixed(1)}k
              {entry.totalTokens != null && ` / ${(entry.totalTokens / 1_000_000).toFixed(2)}M`}
            </span>
          </div>
        )}
        {entry.isolation === 'local_host_runner' && entry.official_eligible === false && (
          <span className="text-muted-foreground">
            {lang === 'zh' ? '本机运行 · 非官方成绩' : 'Host-local run · Ineligible for official ranking'}
          </span>
        )}
      </div>
      {tokenBreakdown && <p className="mt-2 text-xs text-muted-foreground">{tokenBreakdown}</p>}
      {cost?.basis === 'stepfun_preview' && (
        <a href={cost.source} target="_blank" rel="noreferrer" className="mt-2 inline-block text-xs text-muted-foreground underline">
          {lang === 'zh' ? '按 Step 5 Preview Global API 单价估算' : 'Estimated at Step 5 Preview Global API rates'}
        </a>
      )}
      {cost?.basis === 'openai_standard' && (
        <a href={cost.source} target="_blank" rel="noreferrer" className="mt-2 inline-block text-xs text-muted-foreground underline">
          {cost.estimatedUnsplit
            ? (lang === 'zh'
              ? '按公开 Standard API 费率折算（历史未拆分 Codex 用量按实测 xhigh 65/35 输入输出比与 95% 缓存命中校准）'
              : 'Estimated at public Standard API rates (historical unsplit Codex usage calibrated to measured xhigh 65/35 in/out & 95% cache hit)')
            : (lang === 'zh' ? '按公开 Standard API 费率折算' : 'Estimated at public Standard API rates')}
        </a>
      )}
    </div>
  )
}

export function LeaderboardTable({
  entries,
  lang,
  activeId,
  selectedId,
  onSelectId,
  onHoverId,
  onFocusId,
}: LeaderboardTableProps) {
  const tableId = useId()
  const text = copy[lang]

  return (
    <div className="ds-card overflow-hidden font-sans text-foreground">
      <div role="table" aria-label={text.table}>
        <div
          role="row"
          className={`${columns} border-b border-border bg-secondary/50 py-3 text-[11px] font-medium text-muted-foreground`}
        >
          <div role="columnheader">#</div>
          <div role="columnheader">{text.model}</div>
          <div role="columnheader" aria-sort="descending" className="text-right">
            {text.score}
          </div>
          <div role="columnheader" className="hidden text-right md:block">
            Track B
          </div>
          <div role="columnheader" className="hidden text-right md:block">
            Track C
          </div>
          <div role="columnheader" className="hidden text-right md:block">
            Track A
          </div>
          <div role="columnheader" className="hidden text-right md:block">
            {text.time}
          </div>
          <div role="columnheader" className="text-right">{text.cost}</div>
          <div aria-hidden="true" className="hidden md:block" />
        </div>
        <div role="rowgroup">
          {entries.length === 0 && (
            <div role="row">
              <div role="cell" aria-colspan={8} className="px-5 py-8 text-center text-sm text-muted-foreground">
                {text.empty}
              </div>
            </div>
          )}
          {entries.map(({ entry, score, passed, total, ci, psychometrics, cost }, index) => {
            const selected = entry.id === selectedId
            const active = entry.id === activeId
            const id = `${tableId}-${entry.id}`
            const drawerId = `${id}-details`
            const showEffort = entries.some(({ entry: other }) => other.model === entry.model && other.effort !== entry.effort)

            return (
              <Fragment key={entry.id}>
                <div
                  role="row"
                  className={`${columns} cursor-pointer py-3 text-[13px] transition-colors ${
                    index > 0 ? 'border-t border-border' : ''
                  } ${selected ? 'bg-secondary/70' : active ? 'bg-secondary/40' : ''}`}
                  onClick={(event) => {
                    event.currentTarget.querySelector('button')?.focus({ preventScroll: true })
                    onSelectId(entry.id)
                  }}
                  onPointerEnter={(event) => {
                    if (event.pointerType !== 'touch') onHoverId(entry.id)
                  }}
                  onPointerLeave={(event) => {
                    if (event.pointerType !== 'touch') onHoverId(null)
                  }}
                >
                  <div role="cell" className={`${mono} text-xs text-muted-foreground`}>
                    {index + 1}
                  </div>
                  <div role="rowheader" className="min-w-0">
                    <button
                      type="button"
                      title={entry.model}
                      aria-expanded={selected}
                      aria-controls={drawerId}
                      className="flex w-full min-w-0 cursor-pointer items-center gap-2 text-left focus-visible:outline-none"
                      onFocus={() => onFocusId(entry.id)}
                      onBlur={() => onFocusId(null)}
                    >
                      <FamilyDot family={entry.family} className="size-2 shrink-0" />
                      <span className="flex min-w-0 flex-wrap items-baseline gap-x-2">
                        <span className="min-w-0 break-words font-medium text-foreground">{entry.model}</span>
                        <span className={`${mono} shrink-0 text-[11px] text-muted-foreground ${showEffort ? '' : 'hidden sm:inline'}`}>
                          [{entry.effort}]
                        </span>
                      </span>
                    </button>
                  </div>
                  <div
                    role="cell"
                    title={ci ? `${passed}/${total} · 95% Wilson CI ${ci.low.toFixed(1)}%–${ci.high.toFixed(1)}% (±${ci.halfWidth.toFixed(1)} pp)` : undefined}
                    className="flex items-center justify-end gap-1.5"
                  >
                    <span className={`${mono} font-medium text-foreground`}>{score.toFixed(1)}%</span>
                    <ChevronDown
                      aria-hidden="true"
                      className={`size-3 shrink-0 text-muted-foreground transition-transform ${
                        selected ? 'rotate-180' : ''
                      }`}
                    />
                  </div>
                  <div role="cell" className={`${mono} hidden text-right text-muted-foreground md:block`}>
                    {entry.tracks.B.pct === null ? '—' : `${entry.tracks.B.pct.toFixed(1)}%`}
                  </div>
                  <div role="cell" className={`${mono} hidden text-right text-muted-foreground md:block`}>
                    {entry.tracks.C.pct === null ? '—' : `${entry.tracks.C.pct.toFixed(1)}%`}
                  </div>
                  <div role="cell" className={`${mono} hidden text-right text-muted-foreground md:block`}>
                    {entry.tracks.A2.pct === null ? '—' : `${entry.tracks.A2.pct.toFixed(1)}%`}
                  </div>
                  <div role="cell" className={`${mono} hidden text-right text-muted-foreground md:block`}>
                    {entry.avgSolveSeconds}s
                  </div>
                  <div role="cell" className={`${mono} whitespace-nowrap text-right text-xs text-muted-foreground`}>
                    {cost ? (
                      <>
                        {formatCost(cost.amounts, cost.currency, lang)}
                        {cost.covered < cost.total && (
                          <span className="block text-[10px]">
                            {cost.covered}/{cost.total} {lang === 'zh' ? '项' : 'items'}
                          </span>
                        )}
                      </>
                    ) : <span aria-label={text.unavailable}>—</span>}
                  </div>
                  <div aria-hidden="true" className="hidden min-w-0 md:block">
                    <ScoreBar entry={entry} score={score} />
                  </div>
                </div>
                <div
                  id={drawerId}
                  role="row"
                  hidden={!selected}
                  className="border-t border-border bg-secondary/25"
                >
                  {selected && <EntryDetails entry={entry} passed={passed} total={total} ci={ci} psychometrics={psychometrics} cost={cost} lang={lang} />}
                </div>
              </Fragment>
            )
          })}
        </div>
      </div>
    </div>
  )
}
