import { ArrowRight, ArrowUpRight } from 'lucide-react'
import { useState } from 'react'
import { CapabilityProfileSection } from '../components/CapabilityProfileSection'
import { CaseStudyReplay } from '../components/CaseStudyReplay'
import { ReleaseResults } from '../components/ReleaseResults'
import { LeaderboardSection } from '../components/LeaderboardSection'
import { COPY, CURATED_EXAMPLE_COPY, TRACK_META } from '../data/i18n'
import { CURATED_EXAMPLE_IDS } from '../data/leaderboard'
import type { Lang, RouteId, TaskBankData, TaskItem, TrackId } from '../types'

interface HomePageProps {
  bank: TaskBankData
  lang: Lang
  onNavigate: (route: RouteId, anchor?: string) => void
  onSelectTask: (task: TaskItem) => void
}

const STAGE_DIAGRAMS: Record<
  TrackId,
  {
    code: string
    stage: string
    titleEn: string
    titleZh: string
    nodes: Array<{ id: string; x: number; y: number; w: number; label: string; tone: 'neutral' | 'brand' | 'pass' | 'fail' }>
    edges: Array<{ d: string; label?: string; lx?: number; ly?: number; dashed?: boolean; fail?: boolean }>
  }
> = {
  B: {
    code: 'Track B',
    stage: '0-1',
    titleEn: 'Mechanism Design',
    titleZh: '机制设计',
    nodes: [
      { id: 'init', x: 36, y: 34, w: 96, label: 'IDLE', tone: 'neutral' },
      { id: 'run', x: 220, y: 34, w: 112, label: 'ACTIVE', tone: 'brand' },
      { id: 'done', x: 420, y: 34, w: 112, label: 'COMMIT', tone: 'pass' },
      { id: 'cancel', x: 220, y: 122, w: 112, label: 'CANCEL', tone: 'fail' },
      { id: 'clean', x: 420, y: 122, w: 112, label: 'DRAINED', tone: 'neutral' },
    ],
    edges: [
      { d: 'M132 51 H218', label: 'spawn', lx: 175, ly: 42 },
      { d: 'M332 51 H418', label: 'ack', lx: 375, ly: 42 },
      { d: 'M276 68 V120', label: 'abort', lx: 252, ly: 98, fail: true },
      { d: 'M332 139 H418', label: 'reap', lx: 375, ly: 130 },
      { d: 'M476 68 V96 H294', label: 'drop stale', lx: 396, ly: 88, dashed: true, fail: true },
    ],
  },
  C: {
    code: 'Track C',
    stage: '1-99',
    titleEn: 'Engineering Implementation',
    titleZh: '工程实现',
    nodes: [
      { id: 'req', x: 36, y: 34, w: 102, label: 'REQ_A / B', tone: 'neutral' },
      { id: 'iso', x: 220, y: 34, w: 118, label: 'ISOLATED', tone: 'brand' },
      { id: 'wal', x: 422, y: 34, w: 110, label: 'DURABLE', tone: 'pass' },
      { id: 'kill', x: 220, y: 122, w: 118, label: 'SIGKILL', tone: 'fail' },
      { id: 'rec', x: 422, y: 122, w: 110, label: 'RECOVER', tone: 'pass' },
    ],
    edges: [
      { d: 'M138 51 H218', label: 'no-block', lx: 178, ly: 42 },
      { d: 'M338 51 H420', label: 'fsync', lx: 379, ly: 42 },
      { d: 'M279 68 V120', label: 'kill -9', lx: 249, ly: 98, fail: true },
      { d: 'M338 139 H420', label: 'replay', lx: 379, ly: 130 },
      { d: 'M477 122 V70', label: 'idempotent', lx: 520, ly: 98, dashed: true },
    ],
  },
  A2: {
    code: 'Track A',
    stage: '99-100',
    titleEn: 'Diagnosis & Repair',
    titleZh: '理解与修复',
    nodes: [
      { id: 'repo', x: 36, y: 34, w: 108, label: 'OSS_REPO', tone: 'neutral' },
      { id: 'a1', x: 214, y: 34, w: 116, label: 'A1_DIAGNOSE', tone: 'brand' },
      { id: 'sym', x: 36, y: 122, w: 108, label: 'OSS_REPO', tone: 'neutral' },
      { id: 'a2', x: 214, y: 122, w: 116, label: 'A2_PATCH', tone: 'brand' },
      { id: 'joint', x: 414, y: 78, w: 118, label: 'A1 ∧ A2 · PASS', tone: 'pass' },
    ],
    edges: [
      { d: 'M144 51 H212', label: 'predict', lx: 179, ly: 42 },
      { d: 'M144 139 H212', label: 'symptom', lx: 179, ly: 130 },
      { d: 'M330 51 H473 V76' },
      { d: 'M330 139 H473 V114', label: 'F2P ∧ P2P', lx: 400, ly: 130 },
    ],
  },
}

function StageDiagram({ lang }: { lang: Lang }) {
  const [stage, setStage] = useState<TrackId>('B')
  const spec = STAGE_DIAGRAMS[stage]
  const zh = lang === 'zh'

  const nodeStyle = (tone: 'neutral' | 'brand' | 'pass' | 'fail') => {
    if (tone === 'brand') return { fill: 'var(--brand)', stroke: 'none', text: '#ffffff' }
    if (tone === 'pass') return { fill: 'var(--pass)', stroke: 'none', text: '#ffffff' }
    if (tone === 'fail') return { fill: 'var(--fail)', stroke: 'none', text: '#ffffff' }
    return { fill: 'var(--secondary)', stroke: 'var(--border)', text: 'var(--foreground)' }
  }

  return (
    <div className="ds-card mx-auto mt-12 max-w-[780px] overflow-hidden text-left">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-3 sm:px-6">
        <div role="tablist" className="flex flex-wrap items-center gap-1 text-xs">
          {(['B', 'C', 'A2'] as const).map((id) => {
            const item = STAGE_DIAGRAMS[id]
            const active = stage === id
            return (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setStage(id)}
                className={`cursor-pointer rounded-full px-3 py-1 transition-colors ${
                  active
                    ? 'bg-secondary font-medium text-foreground'
                    : 'text-muted-foreground hover:text-foreground'
                }`}
              >
                <span>{zh ? item.titleZh : item.titleEn}</span>
                <span className="ml-1.5 font-mono text-[10.5px] opacity-65">({item.stage})</span>
              </button>
            )
          })}
        </div>
        <span className="font-mono text-xs tabular-nums text-muted-foreground">
          {spec.code} · {zh ? '示意图' : 'Example'}
        </span>
      </div>

      <div className="px-4 pb-5 pt-2 sm:px-6 sm:py-7">
        <svg
          viewBox="0 0 572 178"
          className="h-auto w-full select-none"
          role="img"
          aria-label={zh ? spec.titleZh : spec.titleEn}
        >
          <defs>
            <marker id="slb-arr" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M0 1 L7 4 L0 7 Z" fill="var(--muted-foreground)" />
            </marker>
            <marker id="slb-arr-fail" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M0 1 L7 4 L0 7 Z" fill="var(--fail)" />
            </marker>
          </defs>

          {spec.edges.map((edge, idx) => (
            <g key={idx}>
              <path
                d={edge.d}
                fill="none"
                stroke={edge.fail ? 'var(--fail)' : 'var(--muted-foreground)'}
                strokeWidth="1.4"
                strokeDasharray={edge.dashed ? '4 3' : undefined}
                markerEnd={edge.fail ? 'url(#slb-arr-fail)' : 'url(#slb-arr)'}
                opacity={edge.fail ? 0.9 : 0.7}
              />
              {edge.label && edge.lx != null && edge.ly != null && (
                <text
                  x={edge.lx}
                  y={edge.ly}
                  textAnchor="middle"
                  className="font-mono text-[10.5px]"
                  fill={edge.fail ? 'var(--fail)' : 'var(--muted-foreground)'}
                >
                  {edge.label}
                </text>
              )}
            </g>
          ))}

          {spec.nodes.map((node) => {
            const st = nodeStyle(node.tone)
            return (
              <g key={node.id}>
                <rect
                  x={node.x}
                  y={node.y}
                  width={node.w}
                  height="34"
                  rx="8"
                  fill={st.fill}
                  stroke={st.stroke}
                  strokeWidth={st.stroke === 'none' ? 0 : 1}
                />
                <text
                  x={node.x + node.w / 2}
                  y={node.y + 20.5}
                  textAnchor="middle"
                  className="font-mono text-[11px] font-medium"
                  fill={st.text}
                >
                  {node.label}
                </text>
              </g>
            )
          })}
        </svg>
        <p className="mt-1 text-xs leading-5 text-muted-foreground sm:hidden">
          {zh ? TRACK_META[stage].verifierSummaryZh : TRACK_META[stage].verifierSummaryEn}
        </p>
      </div>
    </div>
  )
}

export function HomePage({ bank, lang, onNavigate, onSelectTask }: HomePageProps) {
  const t = COPY[lang]
  const zh = lang === 'zh'

  const exampleTasks: TaskItem[] = CURATED_EXAMPLE_IDS.map((id) =>
    bank.tasks.find((item) => item.task_id === id),
  ).filter((item): item is TaskItem => Boolean(item))

  return (
    <div className="pb-20 sm:pb-28">
      {/* Section 0 — Hero (DeepSeek Sky-Grid in Light / DSH Deep-Sea Aurora in Dark) */}
      <section className="ds-hero-sky relative">
        <header className="relative mx-auto max-w-5xl px-4 pb-16 pt-28 text-center sm:px-6 sm:pb-20 sm:pt-36">
          <h1 className="font-display mx-auto max-w-3xl text-[min(9.7vw,38px)] font-semibold leading-[1.1] tracking-[-0.03em] text-foreground sm:text-[58px]">
            StateLogic-Bench
          </h1>
          <p className="font-display mx-auto mt-2.5 max-w-2xl text-[22px] font-medium leading-snug tracking-[-0.015em] text-foreground/82 sm:text-[32px]">
            {zh ? '真实软件的状态逻辑评测' : 'Real-World Software State Logic'}
          </p>

          <p className="mx-auto mt-5 max-w-[48ch] text-[15px] leading-relaxed text-muted-foreground text-balance sm:text-[17px]">
            {t.hero.subtitle}
          </p>

          <div className="mt-8 flex flex-wrap items-center justify-center gap-3">
            <a
              href="#leaderboard"
              className="ds-btn-primary h-11 px-6 text-[14.5px]"
            >
              <span>{t.hero.viewResults}</span>
              <ArrowRight className="size-4" />
            </a>
            <button
              type="button"
              onClick={() => onNavigate('run')}
              className="ds-btn-secondary h-11 px-6 text-[14.5px]"
            >
              <span>{t.hero.runBench}</span>
            </button>
            <button
              type="button"
              onClick={() => onNavigate('data')}
              className="inline-flex h-11 cursor-pointer items-center gap-1 rounded-full px-4 text-sm text-foreground/75 transition-colors hover:text-foreground"
            >
              <span>{t.hero.exploreData} ({bank.total_tasks})</span>
              <ArrowUpRight className="size-3.5" />
            </button>
          </div>

          <StageDiagram lang={lang} />
        </header>
      </section>

      {/* Main Content Column */}
      <div className="mx-auto max-w-5xl px-4 sm:px-6">
        {/* Section 1 — Leaderboard */}
        <section id="leaderboard" className="mt-4 scroll-mt-24 sm:mt-6">
          <ReleaseResults lang={lang} bank={bank} onSelectTask={onSelectTask} />
          <LeaderboardSection lang={lang} />
        </section>

        {/* Section 2 — Editorial Overview */}
        <section className="article-prose mt-16 max-w-3xl sm:mt-20">
          <p>{t.editorial.lead}</p>
          <ul>
            {t.editorial.points.map((pt) => (
              <li key={pt.title}>
                <strong>{pt.title}</strong>
                {' · '}
                {pt.body}
              </li>
            ))}
          </ul>
          <p>{t.editorial.closing}</p>
        </section>

        {/* Section 3 — Task Examples */}
        <section id="tasks" className="mt-16 scroll-mt-24 sm:mt-20">
          <div className="mb-6 flex items-baseline justify-between gap-4">
            <h2 className="font-display text-2xl font-semibold tracking-[-0.025em] text-foreground sm:text-[28px]">
              {t.examples.heading}
            </h2>
            <button
              type="button"
              onClick={() => onNavigate('data')}
              className="inline-flex cursor-pointer items-center gap-1 text-sm text-muted-foreground transition-colors hover:text-foreground"
            >
              <span>{t.examples.viewAll} ({bank.total_tasks})</span>
              <ArrowRight className="size-3.5" />
            </button>
          </div>

          <a href="#/run#candidate" className="mb-5 inline-flex items-center gap-2 text-sm text-[var(--brand)] hover:underline">
            {zh ? '试跑 v3.1 候选题 · 12 题，独立于正式榜' : 'Try the 12 v3.1 candidates · separate from the leaderboard'}
            <ArrowRight className="size-3.5" />
          </a>
          <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 lg:grid-cols-3">
            {exampleTasks.map((task) => {
              const tm = TRACK_META[task.track]
              const repoOrId = task.upstream_repo
                ? `${task.upstream_repo}${task.pr_number ? `#${task.pr_number}` : ''}`
                : task.task_id
              return (
                <button
                  key={task.task_id}
                  type="button"
                  onClick={() => onSelectTask(task)}
                  className="ds-panel group flex cursor-pointer flex-col p-4 text-left transition-colors hover:border-[var(--brand)]/50"
                >
                  <h3 className="truncate font-display text-[15px] font-semibold leading-snug text-foreground group-hover:text-[var(--brand)] transition-colors">
                    {zh ? (task.title_zh ?? task.title) : task.title}
                  </h3>
                  <p className="mt-1.5 line-clamp-3 text-[13px] leading-relaxed text-muted-foreground">
                    {CURATED_EXAMPLE_COPY[task.task_id]?.[lang] ?? (zh ? (task.summary_zh ?? task.summary) : task.summary)}
                  </p>
                  <div className="mt-auto flex items-center justify-between gap-3 pt-4 text-[11px] text-muted-foreground">
                    <span className="truncate font-mono">{repoOrId}</span>
                    <span className="shrink-0 font-mono text-[10px] uppercase tracking-wider text-foreground">
                      {tm.code}
                    </span>
                  </div>
                </button>
              )
            })}
          </div>
        </section>

        {/* Section 3.5 — Interactive Failure Case Study Replays */}
        <section id="case-studies" className="mt-16 scroll-mt-24 sm:mt-20">
          <div className="mb-2 flex items-baseline justify-between gap-4">
            <div>
              <h2 className="font-display text-2xl font-semibold tracking-[-0.025em] text-foreground sm:text-[28px]">
                {zh ? '真实翻车轨迹回放' : 'Real Failure Trace Replays'}
              </h2>
              <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-muted-foreground">
                {zh
                  ? '主流代码榜测 AI 能不能把快乐路径写出来；SLB 测它写出来的软件在并发、打断、强杀崩溃与遗留状态碰撞时到底会不会崩。'
                  : 'Most coding benchmarks test happy paths; SLB replays how models break under concurrency, cancellation, SIGKILL crashes, and hidden legacy state.'}
              </p>
            </div>
            <button
              type="button"
              onClick={() => onNavigate('blog')}
              className="inline-flex shrink-0 cursor-pointer items-center gap-1 text-sm text-muted-foreground transition-colors hover:text-foreground"
            >
              <span>{zh ? '深度解析' : 'Read analysis'}</span>
              <ArrowRight className="size-3.5" />
            </button>
          </div>
          <CaseStudyReplay lang={lang} />
        </section>

        {/* Section 4 — Capability Breakdown */}
        <section id="capability-profile" className="mt-16 scroll-mt-24 sm:mt-20">
          <CapabilityProfileSection lang={lang} />
        </section>
      </div>

      {/* Section 5 — DSH Dark Atmospheric Blog Band */}
      <section id="methodology" className="mx-auto mt-20 max-w-5xl scroll-mt-24 px-4 sm:mt-24 sm:px-6">
        <div className="ds-dark-band p-8 text-white sm:p-10 lg:p-12">
          <div className="grid grid-cols-1 gap-x-12 gap-y-10 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.7fr)] lg:gap-x-16">
            <div className="flex flex-col gap-6 sm:gap-7 lg:justify-center">
              <h2 className="font-display max-w-[14ch] text-[30px] font-semibold leading-[1.08] tracking-[-0.03em] text-balance sm:text-[38px] lg:text-[42px]">
                {t.blogOutline.heading}
              </h2>
              <button
                type="button"
                onClick={() => onNavigate('blog')}
                className="inline-flex h-11 w-fit cursor-pointer items-center gap-2 rounded-full bg-white px-6 text-[14px] font-medium text-[#090c12] transition-colors hover:bg-[#e6ecf7] sm:text-[15px]"
              >
                <span>{t.blogOutline.open}</span>
                <ArrowRight className="size-4" />
              </button>
            </div>

            <ol>
              {t.blogOutline.items.map((item) => (
                <li
                  key={item.num}
                  className="border-b border-[#22293a] first:border-t first:border-[#22293a]"
                >
                  <button
                    type="button"
                    onClick={() => onNavigate('blog', item.anchor)}
                    className="group flex w-full cursor-pointer items-baseline gap-5 rounded-lg px-2.5 py-4 text-left transition-colors hover:bg-white/[0.05]"
                  >
                    <span className="w-6 shrink-0 font-mono text-[11px] tabular-nums text-[#6799fe]">
                      {item.num}
                    </span>
                    <div className="flex min-w-0 flex-1 flex-col gap-y-0.5 sm:flex-row sm:flex-wrap sm:items-baseline sm:justify-between sm:gap-x-3">
                      <span className="text-[15px] leading-snug text-white sm:text-base">
                        {item.title}
                      </span>
                      <span className="text-[12px] leading-snug text-[#8c98ad] sm:text-[13px]">
                        {item.desc}
                      </span>
                    </div>
                  </button>
                </li>
              ))}
            </ol>
          </div>
        </div>
      </section>
    </div>
  )
}
