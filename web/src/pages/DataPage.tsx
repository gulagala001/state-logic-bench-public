import { Search } from 'lucide-react'
import { useRef, useState } from 'react'
import { QUADRANT_LABELS, STATUS_LABELS, TRACK_META } from '../data/i18n'
import type { Lang, QuadrantId, TaskBankData, TaskItem, TrackFilter, TrackId } from '../types'

interface DataPageProps {
  bank: TaskBankData
  lang: Lang
  onSelectTask: (task: TaskItem) => void
}

type FilterOption<T> = { value: T; label: string }
type WaveFilter = 'all' | TaskItem['wave']

const tracks = ['B', 'C', 'A2'] as const
const quadrants: QuadrantId[] = ['client_interaction', 'business_collab_server', 'system_tools_lang', 'distributed_physical_control']
type Scope = 'all' | 'new' | 'active' | 'retired' | TaskItem['status']
const pillClass = 'inline-flex shrink-0 items-center gap-1.5 rounded-full border border-border bg-secondary/70 px-2.5 py-0.5 font-mono tabular-nums text-[11px]'
const focusClass = 'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-foreground'

function trackCount(counts: TaskBankData['counts'], track: TrackId) {
  return counts[`track_${track}`]
}

function matchesQuery(task: TaskItem, query: string) {
  if (!query) return true
  const prQuery = query.match(/^(?:pr\s*#?\s*|#\s*)(\d+)$/)
  if (prQuery) return task.pr_number === Number(prQuery[1])

  const text = [
    task.task_id,
    task.title,
    task.title_zh ?? '',
    task.family,
    task.language,
    task.a1_mode,
    task.summary,
    task.summary_zh ?? '',
    task.upstream_repo ?? '',
    task.pr_number === null ? '' : `PR #${task.pr_number} #${task.pr_number}`,
  ].join(' ').toLowerCase()
  return query.split(/\s+/).every((word) => text.includes(word))
}

function FilterChips<T extends string | number>({ label, options, selected, onChange }: {
  label: string
  options: FilterOption<T>[]
  selected: T
  onChange: (value: T) => void
}) {
  return (
    <div role="group" aria-label={label} className="flex flex-wrap items-center gap-1.5">
      <span className="mr-1 text-xs font-medium text-muted-foreground">{label}</span>
      {options.map(({ value, label: option }) => (
        <button
          key={value}
          type="button"
          aria-pressed={selected === value}
          onClick={() => onChange(value)}
          className={`${pillClass} ${focusClass} min-h-7 cursor-pointer leading-4 transition-colors ${
            selected === value ? 'border-foreground/25 bg-secondary font-semibold text-foreground'
              : 'text-muted-foreground hover:border-foreground/25 hover:text-foreground'
          }`}
        >
          {option}
        </button>
      ))}
    </div>
  )
}

function TaskCard({ task, lang, onSelectTask }: Pick<DataPageProps, 'lang' | 'onSelectTask'> & { task: TaskItem }) {
  const track = TRACK_META[task.track]
  const status = STATUS_LABELS[task.status][lang]
  const quadrant = QUADRANT_LABELS[task.quadrant]
  const badgeText = task.upstream_repo && task.pr_number
    ? `${task.upstream_repo.split('/')[1]}#${task.pr_number}`
    : task.status === 'flagship'
      ? (lang === 'en' ? 'flagship' : '旗舰')
      : task.origin_date

  return (
    <button
      type="button"
      aria-haspopup="dialog"
      onClick={() => onSelectTask(task)}
      className={`ds-panel flex h-full w-full min-w-0 cursor-pointer flex-col p-5 text-left transition-colors hover:border-foreground ${focusClass}`}
    >
      <span className="flex w-full flex-wrap items-center gap-x-2.5 gap-y-1.5 font-mono text-[11px] tabular-nums">
        <span className="text-muted-foreground">#{String(task.display_index).padStart(2, '0')}</span>
        <span className="inline-flex items-center gap-1.5">
          <span aria-hidden="true" className="size-2 rounded-full" style={{ backgroundColor: track.cssVar }} />
          {track.code} · {track.stage}
        </span>
        <span className="text-muted-foreground">
          {task.retired_reason ? (lang === 'en' ? 'Archived' : '归档') : (lang === 'en' ? 'Active' : '主榜')}
        </span>
        <span className={`${pillClass} ml-auto text-muted-foreground`} title={status}>
          <span className="sr-only">{status} · </span>
          <span aria-hidden="true" className="size-1.5 rounded-full" style={{ backgroundColor: task.status === 'flagship' ? 'var(--pass)' : 'var(--muted-foreground)' }} />
          {badgeText}
        </span>
      </span>
      <span className="mt-3 text-[15px] leading-snug font-semibold text-foreground">
        {lang === 'zh' ? (task.title_zh ?? task.title) : task.title}
      </span>
      <span className="mt-1 line-clamp-2 text-[13px] leading-relaxed text-muted-foreground">
        {lang === 'zh' ? (task.summary_zh ?? task.summary) : task.summary}
      </span>
      <span className="mt-auto flex w-full min-w-0 items-center justify-between gap-2 pt-4">
        <code className="min-w-0 truncate font-mono text-[11px] tabular-nums text-muted-foreground" title={task.task_id}>{task.task_id}</code>
        <span className={`${pillClass} text-muted-foreground`} title={quadrant[lang]}>{lang === 'en' ? quadrant.shortEn : quadrant.shortZh}</span>
      </span>
    </button>
  )
}

export function DataPage({ bank, lang, onSelectTask }: DataPageProps) {
  const { tasks, counts } = bank
  const [search, setSearch] = useState('')
  const searchRef = useRef<HTMLInputElement>(null)
  const [track, setTrack] = useState<TrackFilter>('all')
  const [quadrant, setQuadrant] = useState<QuadrantId | 'all'>('all')
  const [wave, setWave] = useState<WaveFilter>('all')
  const [scope, setScope] = useState<Scope>('all')
  const en = lang === 'en'
  const all = { value: 'all', label: en ? 'All' : '全部' } as const
  const total = tasks.length
  const waves = Array.from(new Set(tasks.map((task) => task.wave))).sort((a, b) => a - b)
  const query = search.trim().toLowerCase()
  const active = search.length > 0 || track !== 'all' || quadrant !== 'all' || wave !== 'all' || scope !== 'all'
  const newest = waves[waves.length - 1]
  const retired = tasks.filter((t) => t.retired_reason).length
  const inScope = (task: TaskItem) => {
    switch (scope) {
      case 'all': return true
      case 'new': return task.wave === newest
      case 'active': return !task.retired_reason
      case 'retired': return Boolean(task.retired_reason)
      default: return task.status === scope
    }
  }
  const filtered = tasks.filter((task) => (
    (track === 'all' || task.track === track) &&
    (quadrant === 'all' || task.quadrant === quadrant) &&
    (wave === 'all' || task.wave === wave) &&
    inScope(task) &&
    matchesQuery(task, query)
  )).sort((a, b) => a.display_index - b.display_index)

  const reset = () => {
    setSearch('')
    setTrack('all')
    setQuadrant('all')
    setWave('all')
    setScope('all')
    searchRef.current?.focus()
  }
  const resetLabel = en ? 'Reset filters' : '重置筛选'
  const quadrantNames = ['Client', 'Business', 'Systems', 'Distributed']
  const searchLabel = en ? 'Search task bank' : '搜索题库'

  return (
    <div className="mx-auto max-w-5xl px-4 pb-14 pt-24 font-sans text-foreground sm:px-6 sm:pt-28" lang={en ? 'en' : 'zh-CN'}>
      <header>
        <p className="mb-2 font-mono text-xs text-muted-foreground">{en ? 'Tasks' : '题库'} · {bank.snapshot}</p>
        <h1 className="font-display text-3xl leading-tight font-semibold tracking-[-0.03em] sm:text-4xl">
          {en ? `v3 task bank · ${total} public tasks` : `v3 题库 · ${total} 道公开题`}
        </h1>
        <p className="mt-3 text-sm leading-6 text-muted-foreground">
          {en ? `${total - retired} active · ${retired} archived. ` : `主榜 ${total - retired} 题，归档 ${retired} 题。`}
          <a className="text-brand hover:underline" href="#/run#candidate">
            {en ? 'Explore the separate v3.1 research panel' : '另看独立的 v3.1 候选题'}
          </a>
        </p>
      </header>

      <div role="group" aria-label={en ? 'Task distribution by track' : '各赛道题量'} className="mt-6 mb-5 flex gap-1.5">
        {tracks.map((id) => {
          const meta = TRACK_META[id]
          const count = trackCount(counts, id)
          const pressed = track === id
          return (
            <button
              key={id}
              type="button"
              style={{ flex: `${count} 0 0%` }}
              aria-pressed={pressed}
              onClick={() => setTrack(pressed ? 'all' : id)}
              className={`group flex min-w-0 cursor-pointer flex-col rounded-sm text-left ${focusClass}`}
            >
              <span
                aria-hidden="true"
                style={{ backgroundColor: meta.cssVar }}
                className={`block h-1.5 rounded-sm transition-opacity group-hover:opacity-100 ${track === 'all' || pressed ? '' : 'opacity-35'}`}
              />
              <span className={`mt-2 flex flex-wrap items-baseline gap-x-1.5 font-mono text-[10px] tabular-nums sm:text-xs ${pressed ? 'font-semibold text-foreground' : 'text-muted-foreground group-hover:text-foreground'}`}>
                <span className="whitespace-nowrap"><span className="hidden sm:inline">{meta.code}</span><span className="sm:hidden">{id[0]}</span> ({meta.stage})</span>
                <span className="font-medium text-foreground">{count}</span>
              </span>
            </button>
          )
        })}
      </div>

      <section aria-label={en ? 'Task filters' : '题库筛选'} className="border-b border-border pb-5">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <label className="relative block min-w-0 flex-1">
            <span className="sr-only">{searchLabel}</span>
            <Search className="pointer-events-none absolute top-1/2 left-3.5 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
            <input
              ref={searchRef}
              type="search"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder={en ? 'Search by title, ID, OSS repo, or PR…' : '按标题、ID、开源仓库或 PR 号搜索…'}
              className={`h-10 w-full rounded-full border border-border bg-card pr-4 pl-10 text-sm text-foreground placeholder:text-muted-foreground ${focusClass}`}
            />
          </label>
          <div role="group" aria-label={en ? 'Filter by track' : '按赛道筛选'} className="inline-flex h-10 w-full items-center rounded-full border border-border bg-secondary p-0.5 sm:w-fit">
            {(['all', ...tracks] as const).map((id) => (
              <button
                key={id}
                type="button"
                aria-pressed={track === id}
                onClick={() => setTrack(id)}
                className={`inline-flex h-full flex-1 cursor-pointer items-center justify-center rounded-full px-1 font-mono text-[11px] whitespace-nowrap tabular-nums transition-all sm:flex-none sm:px-3 ${focusClass} ${
                  id === track
                    ? 'bg-card font-medium text-foreground shadow-[0_1px_3px_rgba(18,32,56,0.1)] dark:bg-[#272f42] dark:text-white dark:shadow-none'
                    : 'text-muted-foreground hover:text-foreground'
                }`}
              >
                <span>
                  {id === 'all' ? all.label : <><span className="hidden sm:inline">{TRACK_META[id].code}</span><span className="sm:hidden">{id[0]}</span></>}
                  {' '}({id === 'all' ? total : trackCount(counts, id)})
                </span>
              </button>
            ))}
          </div>
        </div>

        <div className="mt-4 grid gap-x-6 gap-y-2.5 lg:grid-cols-2">
          <FilterChips label={en ? 'Quadrant' : '象限'} selected={quadrant} onChange={setQuadrant} options={[
            all, ...quadrants.map((value, index) => ({ value, label: en ? quadrantNames[index] : QUADRANT_LABELS[value].shortZh })),
          ]} />
          <FilterChips label={en ? 'Wave' : '批次'} selected={wave} onChange={setWave} options={[
            all, ...waves.map((value) => ({ value, label: value === 0 ? (en ? 'Flagship' : '旗舰') : `W${value}` })),
          ]} />
          <FilterChips<Scope> label={en ? 'Set' : '范围'} selected={scope} onChange={setScope} options={[
            all,
            { value: 'new', label: (en ? 'New ' : '新增 ') + tasks.filter((t) => t.wave === newest).length },
            { value: 'active', label: (en ? 'Active ' : '主榜 ') + (total - retired) },
            { value: 'retired', label: (en ? 'Archived ' : '归档 ') + retired },
            { value: 'flagship', label: STATUS_LABELS.flagship[lang] },
            { value: 'frozen_public', label: STATUS_LABELS.frozen_public[lang] },
          ]} />
        </div>
      </section>

      <div className="mt-4 mb-2.5 flex min-h-7 items-center justify-between gap-3">
        <p role="status" className="text-xs text-muted-foreground">
          {en ? <>Showing <span className="font-mono tabular-nums text-foreground">{filtered.length}</span> of <span className="font-mono tabular-nums">{total}</span> tasks</>
            : <>显示 <span className="font-mono tabular-nums text-foreground">{filtered.length}</span> 道题，共 <span className="font-mono tabular-nums">{total}</span> 道</>}
        </p>
        {active && (
          <button type="button" onClick={reset} className={`cursor-pointer rounded-sm text-xs font-medium text-muted-foreground underline decoration-border underline-offset-4 hover:text-foreground hover:decoration-foreground ${focusClass}`}>
            {resetLabel}
          </button>
        )}
      </div>
      {filtered.length ? (
        <ul className="grid grid-cols-1 gap-3.5 md:grid-cols-2">
          {filtered.map((task) => <li key={task.task_id} className="min-w-0"><TaskCard task={task} lang={lang} onSelectTask={onSelectTask} /></li>)}
        </ul>
      ) : (
        <div className="rounded-xl border border-border bg-card p-5 py-12 text-center">
          <h2 className="text-sm font-semibold">{en ? 'No tasks match your filters' : '没有符合条件的题目'}</h2>
          <p className="mt-1 text-sm text-muted-foreground">{en ? 'Try a different search or clear the filters to see the full task bank.' : '请尝试更换关键词，或清除筛选以查看全部题目。'}</p>
          <button type="button" onClick={reset} className={`mt-4 cursor-pointer rounded-md border border-border bg-secondary/70 px-3 py-1.5 text-xs font-medium transition-colors hover:border-foreground/25 ${focusClass}`}>
            {resetLabel}
          </button>
        </div>
      )}
    </div>
  )
}
