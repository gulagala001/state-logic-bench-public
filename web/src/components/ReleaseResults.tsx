import { useState } from 'react'
import { ChevronDown } from 'lucide-react'
import data from '../data/v3Results.json'
import { PROJECT_URL } from '../data/i18n'
import type { Lang, TaskBankData, TaskItem } from '../types'
import { SegmentedControl } from './LeaderboardSection'

type Track = 'B' | 'C' | 'A'
type Counts = Record<Track, number>
type Observed = { passed: number; observed: number }
type View = 'common' | 'delta' | 'active'
type Statistics = {
  tasks: string[]
  intervals: Record<string, number[]>
  pairs: {
    model_a: string; model_b: string; wins_a: number; wins_b: number; diff_pct: number
    ci_low_pct: number; ci_high_pct: number; p_value: number
  }[]
}
interface Run {
  id: string
  model: string
  effort: string
  harness: string
  version: string
  officialEligible: boolean
  passed: number
  byTrack: Counts
  outcomes: Record<string, string>
  unavailable: { task: string; part: string; reason: string }[]
  measured: Record<'B' | 'A2' | 'A1Scenarios' | 'A1Repro', Observed>
  seconds: number
  tokens: number
  tokenItems: number
  carry: (Observed & { byTrack: Counts; missing: string[]; solved: string[] }) | null
  toolPolicy: { initialItems: number; restrictedItems: number; linkedSessions: Record<string, number> } | null
}

const tracks: Track[] = ['B', 'C', 'A']
const runs = data.models as Run[]
const statistics: Record<View | 'overlap', Statistics> = data.statistics
const tasks = Object.entries(data.tasks)
const commonCount = statistics.common.tasks.length
const viewName = (view: View, zh: boolean) => {
  if (view === 'common') return zh ? `共同 ${commonCount} 题` : `Shared ${commonCount}`
  if (view === 'active') return zh ? '滚动主榜 48' : 'Active 48'
  return zh ? '新增 12 题' : 'New 12'
}
const displayName = (id: string) => id.split('@')[0].replace(/^step-5-global$/, 'Step-5 Global')
const shortName = (task: TaskItem, zh: boolean) => task.upstream_repo?.split('/').pop() ?? (zh ? task.title_zh : task.title)
const labels = {
  zh: { B: '机制设计', C: '工程实现', A: '理解与修复' },
  en: { B: 'Design', C: 'Implementation', A: 'Diagnosis & repair' },
}
const parts = {
  zh: { B: '四项检查', C: '功能 / 并发 / 恢复', A: '理解 / 修复' },
  en: { B: 'Four gates', C: 'Function / concurrency / recovery', A: 'Diagnosis / repair' },
}
const verdicts: Record<Lang, Record<string, string>> = {
  zh: { P: '通过', F: '失败', I: '无效', '?': '未定' },
  en: { P: 'Pass', F: 'Fail', I: 'Invalid', '?': 'Inconclusive' },
}
const fraction = (v: Observed) => v.observed ? `${v.passed}/${v.observed}` : '—'

type Props = { lang: Lang; bank: TaskBankData; onSelectTask: (task: TaskItem) => void }

// Count a task once, not once per profile. Missing observations are excluded by
// the same intersection used for the leaderboard and its paired comparisons.
const shared = tasks.filter(([id]) => statistics.common.tasks.includes(id)).map(([id, track]) => {
  const passed = runs.filter(run => /^P+$/.test(run.outcomes[id])).length
  return { id, track, passed, group: passed === 0 ? 'none' : passed === runs.length ? 'all' : 'mixed' }
})
const groups = ['mixed', 'all', 'none'] as const

function SharedOutcomes({ lang, bank, onSelectTask }: Props) {
  if (!shared.length || runs.length < 2) return null
  const zh = lang === 'zh'
  const names = zh
    ? { mixed: '部分通过', all: '全部通过', none: '均未通过' }
    : { mixed: 'Mixed', all: 'All passed', none: 'None passed' }
  const mixed = shared.filter(t => t.group === 'mixed').length
  // Even a unanimous sweep of the discordant pairs has two possible directions.
  const smallestP = Math.min(1, 2 ** (1 - mixed))
  const all = shared.filter(t => t.group === 'all').length
  const none = shared.length - mixed - all
  return (
    <details className="group mt-4 rounded-lg border border-border text-xs">
      <summary className="flex cursor-pointer list-none items-center gap-3 px-4 py-3 [&::-webkit-details-marker]:hidden">
        <span className="min-w-0 flex-1 leading-5">
          <span className="block font-medium">
            {zh ? `${shared.length} 道共同题中，${mixed} 题只有部分配置通过`
              : `${mixed} of ${shared.length} shared tasks had mixed results`}
          </span>
          <span className="block text-muted-foreground">
            {zh ? `${runs.length} 个配置 · 全部通过 ${all} 题 · 均未通过 ${none} 题`
              : `${runs.length} configurations · All passed: ${all} · None passed: ${none}`}
          </span>
        </span>
        <span className="hidden text-muted-foreground sm:inline">{zh ? '按赛道查看' : 'By track'}</span>
        <ChevronDown aria-hidden="true" className="size-4 shrink-0 text-muted-foreground transition-transform group-open:rotate-180" />
      </summary>
      <div className="border-t border-border px-4 py-3">
        {smallestP >= 0.05 && (
          <p className="mb-2 font-medium leading-5">
            {zh
              ? `只有 ${mixed} 题可能拉开分数。即使同一方独赢这 ${mixed} 题，双侧精确检验的 p 值也不会低于 ${smallestP}，不足以确定稳定排名。`
              : `Only ${mixed} tasks can separate these scores. Even a sweep has a two-sided exact p-value of at least ${smallestP}. This sample cannot establish a stable ranking.`}
          </p>
        )}
        <p className="mb-3 leading-5 text-muted-foreground">
          {zh ? `${data.snapshot} 单轮小样本。每题列出通过配置数 / 总配置数，不代表统计区分度。C 需三档全过，A 需理解和修复都通过。`
            : `${data.snapshot} · One trial, small sample. These are pass counts, not estimates of item discrimination. C requires all three checks; A requires both parts.`}
        </p>
        <div className="grid gap-5 md:grid-cols-3">
          {tracks.map(track => {
            const rows = shared.filter(t => t.track === track)
            if (!rows.length) return null
            const passed = rows.reduce((sum, t) => sum + t.passed, 0)
            const total = rows.length * runs.length
            return (
              <section key={track} className="min-w-0">
                <h4 className="font-semibold">{track} · {labels[lang][track]}</h4>
                <p className="mt-2 text-sm tabular-nums">
                  {zh ? '共同题通过' : 'Shared tasks passed'} {passed}/{total} ({Math.round(100 * passed / total)}%)
                </p>
                <p className="my-1 leading-5 text-muted-foreground">
                  {groups.map(key => `${names[key]} ${rows.filter(t => t.group === key).length}`).join(' · ')}
                </p>
                <ul className="divide-y divide-border/60">
                  {groups.flatMap(key => rows.filter(t => t.group === key)).map(({ id, passed, group }) => {
                    const task = bank.tasks.find(t => t.task_id === id)!
                    return (
                      <li key={id}>
                        <button type="button" onClick={() => onSelectTask(task)}
                          className="flex w-full cursor-pointer items-baseline justify-between gap-3 py-2 text-left leading-5 hover:text-brand">
                          <span className="[overflow-wrap:anywhere]">{zh ? task.title_zh ?? task.title : task.title}</span>
                          <span className={`shrink-0 tabular-nums ${group === 'mixed' ? 'font-semibold text-brand' : 'text-muted-foreground'}`}>
                            {passed}/{runs.length}
                          </span>
                        </button>
                      </li>
                    )
                  })}
                </ul>
              </section>
            )
          })}
        </div>
      </div>
    </details>
  )
}

function Comparisons({ lang, view }: { lang: Lang; view: View | 'overlap' }) {
  const zh = lang === 'zh'
  const { pairs } = statistics[view]
  if (!pairs.length) return null
  return (
    <details className="mt-4 rounded-lg border border-border text-xs">
      <summary className="cursor-pointer px-4 py-3 font-medium">
        {zh ? '查看两两差异与置信区间' : 'Pairwise comparisons and confidence intervals'}
      </summary>
      <div className="overflow-x-auto px-4 pb-3">
        <table className="w-full whitespace-nowrap text-right tabular-nums">
          <thead className="text-muted-foreground">
            <tr>
              <th className="py-2 text-left font-normal">{zh ? '模型组合' : 'Models'}</th>
              <th className="pl-5 font-normal">{zh ? '各自独过' : 'Exclusive wins'}</th>
              <th className="pl-5 font-normal">{zh ? '通过率差（百分点）' : 'Gap (pp)'}</th>
              <th className="pl-5 font-normal">95% CI</th>
              <th className="pl-5 font-normal">McNemar p</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border/60">
            {pairs.map(pair => (
              <tr key={pair.model_a + '/' + pair.model_b}>
                <td className="py-2 text-left">{displayName(pair.model_a)} / {displayName(pair.model_b)}</td>
                <td className="pl-5">{pair.wins_a} / {pair.wins_b}</td>
                <td className="pl-5">{pair.diff_pct.toFixed(1)}</td>
                <td className="pl-5">[{pair.ci_low_pct.toFixed(1)}, {pair.ci_high_pct.toFixed(1)}]</td>
                <td className="pl-5">{pair.p_value ? pair.p_value.toPrecision(3) : '<0.000001'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="px-4 pb-4 leading-5 text-muted-foreground">
        {zh ? '仅比较覆盖完整的配置。差值为前者减后者，采用配对自助法区间与双侧精确 McNemar 检验。p 值未做多重比较校正。'
          : 'Complete runs only. Gaps are first minus second, with paired bootstrap intervals and two-sided exact McNemar tests. P-values are unadjusted for multiple comparisons.'}
      </p>
    </details>
  )
}

function RetainedComparison({ lang }: { lang: Lang }) {
  const zh = lang === 'zh'
  const { tasks: ids, intervals } = statistics.overlap
  const rows = runs.filter(run => intervals[run.id]).map(run => ({
    run,
    passed: ids.filter(tid => run.carry?.solved.includes(tid) || /^P+$/.test(run.outcomes[tid] ?? '')).length,
  })).sort((a, b) => b.passed - a.passed)
  if (rows.length < 2 || ids.length === statistics.active.tasks.length) return null
  return (
    <details className="mt-4 rounded-lg border border-border text-xs">
      <summary className="cursor-pointer px-4 py-3 font-medium leading-5">
        {zh ? `有历史记录的 ${rows.length} 个配置共同覆盖 ${ids.length} 题`
          : `${ids.length} shared tasks across ${rows.length} configurations with historical runs`}
      </summary>
      <div className="px-4 pb-4">
        <p className="mb-3 leading-5 text-muted-foreground">
          {zh ? '只取这些配置都有结果的留用题和新题。各赛道题量有差异，不能折算为 48 题总分。'
            : 'Includes only retained and new tasks with results for all these configurations. The track mix differs from Active 48.'}
        </p>
        <table className="w-full text-right tabular-nums">
          <thead className="text-muted-foreground">
            <tr>
              <th className="text-left font-normal">{zh ? '模型' : 'Model'}</th>
              <th className="font-normal">{zh ? '通过' : 'Solved'}</th>
              <th className="pl-2 font-normal">Wilson 95% CI</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {rows.map(({ run, passed }) => (
              <tr key={run.id}>
                <td className="py-2 pr-2 text-left [overflow-wrap:anywhere]">{displayName(run.id)}</td>
                <td>{passed}/{ids.length}</td>
                <td className="whitespace-nowrap pl-2">{intervals[run.id].map(n => n.toFixed(1) + '%').join(' – ')}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <Comparisons lang={lang} view="overlap" />
      </div>
    </details>
  )
}

function Details({ run, lang, bank, onSelectTask, view }: Props & { run: Run; view: View }) {
  const zh = lang === 'zh'
  const interval = statistics[view].intervals[run.id]
  const missing = view === 'active' ? run.carry?.missing : undefined
  return (
    <div className="bg-secondary/40 px-4 pt-4 pb-5 sm:px-6">
      {interval && (
        <p className="mb-3 text-xs tabular-nums text-muted-foreground">
          {viewName(view, zh)} · {zh ? '95% Wilson 置信区间' : '95% Wilson interval'}
          {' '}{interval[0].toFixed(1)}% – {interval[1].toFixed(1)}%
        </p>
      )}
      {run.unavailable.length > 0 && (
        <div className="mb-3 flex flex-wrap gap-x-3 text-xs leading-5">
          <span>{zh ? '以下作答被服务端安全检查中止，未交卷。' : 'A provider safety check stopped these attempts before submission.'}</span>
          {run.unavailable.map(({ task: tid, part }) => {
            const task = bank.tasks.find(t => t.task_id === tid)!
            return (
              <button key={tid + part} type="button" className="cursor-pointer text-brand hover:underline" onClick={() => onSelectTask(task)}>
                {shortName(task, zh)} · {part}
              </button>
            )
          })}
        </div>
      )}
      {view === 'active' && !run.carry && <p className="mb-3 text-xs">
        {zh ? '缺少上一期同配置的 36 道留用题记录，仅展示新增 12 题。' : 'No matching run on the 36 retained tasks. Only new tasks are shown.'}
      </p>}
      {missing && missing.length > 0 && (
        <p className="mb-3 text-xs leading-5">
          {zh ? '以下留用题缺少可复核的历史提交。' : 'Historical submissions unavailable for these retained tasks. '}
          {missing.map(tid => {
            const task = bank.tasks.find(t => t.task_id === tid)!
            return <button key={tid} type="button" className="mr-3 cursor-pointer text-brand hover:underline"
              onClick={() => onSelectTask(task)}>{zh ? task.title_zh : task.title}</button>
          })}
        </p>
      )}
      <p className="text-sm font-medium">{zh ? '新增 12 题的作答记录' : 'Results on the 12 new tasks'}</p>
      <p className="mt-1.5 text-xs leading-5 text-muted-foreground">
        {run.harness} {run.version} · {run.effort} · {run.officialEligible
          ? (zh ? '双容器隔离' : 'Separate contestant and grader containers')
          : (zh ? '本机作答，容器评分' : 'Host contestant, container grading')}
        {' · '}{(run.seconds / 3600).toFixed(2)} {zh ? '小时累计用时' : 'total hours'}
        {' · '}{run.tokenItems ? run.tokens.toLocaleString('en-US') : '—'} {zh ? '净 Token' : 'net tokens'} ({run.tokenItems}/{data.entries})
      </p>
      {run.toolPolicy && (
        <p className="mt-2 text-xs leading-5 text-muted-foreground">
          {zh ? `前 ${run.toolPolicy.initialItems} 项使用 DSH 默认工具，后 ${run.toolPolicy.restrictedItems} 项关闭了委派工具。用量包含同次作答的关联会话。`
            : `DSH used default tools on ${run.toolPolicy.initialItems} items and disabled delegation on the next ${run.toolPolicy.restrictedItems}. Token counts include linked sessions within an attempt.`}
        </p>
      )}
      <div className="mt-4 grid gap-x-6 gap-y-4 md:grid-cols-3">
        {tracks.map((track) => (
          <div key={track} className="min-w-0">
            <h4 className="flex items-baseline justify-between gap-1 text-xs font-medium">
              <span>{track} · {labels[lang][track]}</span>
              <span className="text-[11px] font-normal text-muted-foreground">{parts[lang][track]}</span>
            </h4>
            <ul className="mt-1.5 divide-y divide-border/70">
              {tasks.filter(([, tr]) => tr === track).map(([tid]) => {
                const task = bank.tasks.find((t) => t.task_id === tid)!
                const title = zh ? task.title_zh ?? task.title : task.title
                const code = run.outcomes[tid]
                const excluded = view === 'common' && !statistics.common.tasks.includes(tid)
                return (
                  <li key={tid}>
                    <button type="button" onClick={() => onSelectTask(task)} title={title}
                      className="flex w-full min-w-0 cursor-pointer items-center gap-2 py-2 text-left text-xs hover:text-brand">
                      <span className="min-w-0 flex-1 truncate">{title}</span>
                      {excluded && <span className="text-[10px] text-muted-foreground">{zh ? '未计入' : 'Excluded'}</span>}
                      <span className="inline-flex shrink-0 gap-1" aria-label={Array.from(code, (c) => verdicts[lang][c]).join(' / ')}>
                        {Array.from(code, (c, i) => (
                          <span key={i} title={verdicts[lang][c]} className={c === 'P' ? 'text-pass' : 'text-foreground'}>
                            {c === 'P' ? '✓' : c === 'F' ? '×' : c}
                          </span>
                        ))}
                      </span>
                    </button>
                  </li>
                )
              })}
            </ul>
          </div>
        ))}
      </div>
      <p className="mt-4 text-xs leading-5 text-muted-foreground">
        {zh ? 'B 安全检查' : 'B safety'} {fraction(run.measured.B)}
        {' · '}{zh ? 'A1 可执行复现' : 'A1 reproducers'} {fraction(run.measured.A1Repro)}
        {' · '}{zh ? '场景预测' : 'Scenario predictions'} {fraction(run.measured.A1Scenarios)}
        {' · '}{zh ? 'A2 无回归' : 'A2 without regressions'} {fraction(run.measured.A2)}
        <br />
        {zh ? '以上仅统计实际观察到的检查。A1 要求复现成功且场景全对。' : 'Observed checks only. A1 requires a valid reproducer and every prediction correct.'}
        {' · '}{zh ? '✓ 通过　× 失败　I 无效　? 未定' : '✓ Pass　× Fail　I Invalid　? Inconclusive'}
      </p>
    </div>
  )
}

export function ReleaseResults(props: Props) {
  const { lang, bank } = props
  const zh = lang === 'zh'
  const [view, setView] = useState<View>(commonCount < tasks.length ? 'common' : 'delta')
  const [open, setOpen] = useState('')
  const active = view === 'active'
  const views: View[] = commonCount < tasks.length ? ['common', 'delta', 'active'] : ['delta', 'active']
  const scope = statistics[view].tasks
  const total = scope.length
  const selected = tasks.filter(([tid]) => scope.includes(tid))
  const excluded = bank.tasks.filter(t => t.task_id in data.tasks && !scope.includes(t.task_id))
    .map(t => shortName(t, zh)).join(zh ? '、' : ', ')
  const rows = runs.map((run) => {
    const carry = active ? run.carry : null
    const observed = selected.filter(([tid]) => !run.outcomes[tid].includes('?'))
    const covered = observed.length + (carry?.observed ?? 0)
    const passed = observed.filter(([tid]) => /^P+$/.test(run.outcomes[tid]))
    const solved = passed.length + (carry?.passed ?? 0)
    const trackScores = tracks.map(tr => {
      const size = scope.filter(tid => tid[0].toUpperCase() === tr).length
      const missing = selected.some(([tid, t]) => t === tr && run.outcomes[tid].includes('?'))
        || (active && (!carry || carry.missing.some(tid => tid[0].toUpperCase() === tr)))
      const count = passed.filter(([, t]) => t === tr).length + (carry?.byTrack[tr] ?? 0)
      return { tr, score: missing ? '—' : `${count}/${size}` }
    })
    return { run, covered, solved, trackScores }
  }).sort((a, b) => b.covered - a.covered || (b.covered === total ? b.solved - a.solved : 0))
  if (!rows.length || data.snapshotSha256 !== bank.snapshot_sha256) return null

  return (
    <div className="mb-16 text-sm sm:mb-20">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-baseline gap-3">
          <h2 className="font-display text-2xl font-semibold tracking-[-0.025em] sm:text-[28px]">
            {zh ? 'v3 评测结果' : 'v3 results'}
          </h2>
          <span className="font-mono text-xs text-muted-foreground">{data.snapshot} · k=1</span>
        </div>
        <SegmentedControl<View>
          label={zh ? '本期范围' : 'Current snapshot view'}
          options={views.map(value => ({ value, label: viewName(value, zh) }))}
          value={view} onChange={setView}
        />
      </div>
      <p className="mt-3 text-[13px] leading-relaxed text-muted-foreground">
        {active
          ? (zh ? '36 道沿用题与 12 道新题合计。只有覆盖完整的配置显示总分。历史与本次运行环境有差异。'
            : 'Combines 36 retained tasks with 12 new ones. Only complete runs have a total. Historical runs used different environments.')
          : view === 'common'
            ? (zh ? `只比较每个配置都有完整判定的新题。${excluded} 有作答中止，未计入共同题。展开可查看全部 12 题。`
              : `Only tasks with results for all configurations count here. Provider stops affected ${excluded}. Expand a row to see all 12 tasks.`)
            : (zh ? '每项只答一轮。C 轨同一份代码要过三档，A 轨理解和修复都要通过。有缺项的配置只显示覆盖和完整分项。'
              : 'One trial per item. C requires the same code to pass all three checks. A requires both parts. Missing results leave the affected totals blank.')}
      </p>
      <div className="mt-3 flex flex-wrap gap-x-5 gap-y-2 text-xs text-brand">
        <a className="hover:underline" href={`${PROJECT_URL}/blob/main/docs/release_report_${data.snapshot}.md`}>
          {zh ? '查看发布报告' : 'Release report'}
        </a>
        <a className="hover:underline" href={`${PROJECT_URL}/blob/main/docs/discrimination.md`}>
          {zh ? '哪些差距可信？' : 'Which gaps hold up?'}
        </a>
        <a className="hover:underline" href={`${PROJECT_URL}/blob/main/web/src/data/v3Results.json`}>
          {zh ? '逐题数据 · JSON' : 'Task results · JSON'}
        </a>
        <a className="hover:underline" href="#/run#suite-runner">
          {zh ? '复现新题或主榜' : 'Reproduce the new tasks or Active 48'}
        </a>
      </div>
      <div className="mt-5 overflow-hidden rounded-xl border border-border">
        <div className="grid grid-cols-[minmax(0,1fr)_repeat(3,36px)_54px] items-center gap-1 bg-secondary/60 px-3 py-3 text-right text-xs text-muted-foreground sm:grid-cols-[minmax(0,1fr)_repeat(3,120px)_84px] sm:px-5">
          <span className="text-left">{zh ? '模型' : 'Model'}</span>
          {tracks.map(tr => <span key={tr}><span className="hidden sm:inline">{labels[lang][tr]}</span><span className="sm:hidden">{tr}</span></span>)}
          <span>{zh ? '通过' : 'Solved'}</span>
        </div>
        {rows.map(({ run, covered, solved, trackScores }) => {
          const expanded = open === run.id
          const name = displayName(run.id)
          return (
            <div key={run.id} className="border-t border-border">
              <button type="button" aria-expanded={expanded} onClick={() => setOpen(expanded ? '' : run.id)}
                className="grid w-full cursor-pointer grid-cols-[minmax(0,1fr)_repeat(3,36px)_54px] items-center gap-1 px-3 py-3.5 text-right text-xs tabular-nums hover:bg-secondary/40 sm:grid-cols-[minmax(0,1fr)_repeat(3,120px)_84px] sm:px-5 sm:text-sm">
                <span className="flex min-w-0 items-center gap-1.5 text-left sm:gap-2">
                  <ChevronDown aria-hidden="true" className={`size-3.5 shrink-0 text-muted-foreground transition-transform ${expanded ? 'rotate-180' : ''}`} />
                  <span className="min-w-0">
                    <span className="block font-medium [overflow-wrap:anywhere]">{name}</span>
                    <span className="mt-1 block text-[11px] text-muted-foreground">
                      {active || covered !== total ? `${zh ? '已覆盖' : 'Coverage'} ${covered}/${total}` : `${run.effort} · ${run.officialEligible ? (zh ? '双容器' : 'Isolated') : (zh ? '本机' : 'Host')}`}
                      {run.toolPolicy && (zh ? ' · 工具设置有变' : ' · Tool settings varied')}
                    </span>
                  </span>
                </span>
                {trackScores.map(({ tr, score }) => <span key={tr}>{score}</span>)}
                <span className="font-semibold text-brand">{covered === total ? `${solved}/${total}` : '—'}</span>
              </button>
              {expanded && <Details run={run} view={view} {...props} />}
            </div>
          )
        })}
      </div>
      <p className="mt-3 text-xs leading-5 text-muted-foreground">
        {active
          ? (zh ? '作答中止或缺少历史答卷时，受影响的分数留空。下方保留上一期的原始成绩。'
            : 'A dash indicates an interrupted attempt or missing historical evidence. The previous snapshot stays frozen below.')
          : (zh ? '所有提交均在断网容器中判分。双容器表示作答端也已隔离。样本较小，单题差异不足以确定稳定排名。'
            : 'All submissions were graded offline in Docker. Isolated runs also used a contestant container. A one-task gap is weak evidence of a stable ranking.')}
      </p>
      {view === 'common' && <SharedOutcomes {...props} />}
      <Comparisons lang={lang} view={view} />
      {active && <RetainedComparison lang={lang} />}
    </div>
  )
}
