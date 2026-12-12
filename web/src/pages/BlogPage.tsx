import { Check, Copy } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import type { MouseEvent } from 'react'
import { CaseStudyReplay } from '../components/CaseStudyReplay'
import { RichText } from '../components/RichText'
import { ACTIVE_VERSION } from '../data/activeResults'
import { useActiveResults } from '../data/ActiveResultsProvider'
import { leaderboardEntries } from '../data/leaderboard'
import { PROJECT_URL } from '../data/i18n'
import type { Lang, RouteId } from '../types'

interface BlogPageProps {
  lang: Lang
  initialAnchor?: string
  onNavigate: (route: RouteId) => void
}

const TOC_ITEMS = [
  { id: 'introduction', en: 'Introduction', zh: '引言', level: 2 },
  { id: 'tasks', en: 'Benchmark Design', zh: '题库与三阶段设计', level: 2 },
  { id: 'track-b', en: '0→1 Mechanism Design', zh: '0→1 机制设计', level: 3 },
  { id: 'track-c', en: '1→99 Engineering Implementation', zh: '1→99 工程实现', level: 3 },
  { id: 'track-a', en: '99→100 State Modeling & Bug Fix', zh: '99→100 状态建模与 Bug 修复', level: 3 },
  { id: 'methodology', en: 'Verification & Methodology', zh: '验证与评测方法', level: 2 },
  { id: 'black-box', en: 'Black-Box Verifiers', zh: '黑盒验证器', level: 3 },
  { id: 'anti-contamination', en: 'Preventing Shortcuts & Contamination', zh: '防捷径与防污染', level: 3 },
  { id: 'results', en: 'Results', zh: '评测结果', level: 2 },
  { id: 'track-analysis', en: 'Performance by Stage & Language', zh: '分阶段与多语言表现', level: 3 },
  { id: 'psychometrics', en: 'Paired Significance & Psychometric Audit', zh: '配对显著性与信度体检', level: 3 },
  { id: 'failure-analysis', en: 'Failure Analysis & Case Studies', zh: '失败模式与真实案例复盘', level: 3 },
  { id: 'limitations', en: 'Limitations and Future Work', zh: '局限与后续工作', level: 2 },
  { id: 'citation', en: 'Citation', zh: '引用', level: 2 },
] as const

const BIBTEX = `@misc{slb2026archive,
  author  = {StateLogic-Bench Team},
  title   = {StateLogic-Bench: v2027.02.0},
  year    = {2026},
  url     = {${PROJECT_URL}/blob/main/docs/pilot_report_v2027.02.0.md},
}`

const formatScore = (value: number | null | undefined) => value == null ? '—' : `${value.toFixed(1)}%`


const LANG_RESULTS = [
  { lang: 'Python', tasks: 19, astra: '73.7%', sol: '68.4%', ds: '26.3%' },
  { lang: 'TypeScript / JS', tasks: 10, astra: '70.0%', sol: '60.0%', ds: '20.0%' },
  { lang: 'Go', tasks: 12, astra: '58.3%', sol: '41.7%', ds: '33.3%' },
  { lang: 'Rust', tasks: 7, astra: '57.1%', sol: '57.1%', ds: '42.9%' },
] as const

function scrollToId(root: HTMLElement | null, id: string) {
  const target = root?.querySelector<HTMLElement>(`#${id}`)
  if (!target) return
  const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  target.scrollIntoView({ behavior: reduced ? 'instant' : 'smooth', block: 'start' })
}

function BibtexBlock({ text, lang }: { text: string; lang: Lang }) {
  const [copied, setCopied] = useState(false)

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      setCopied(false)
    }
  }

  return (
    <div className="ds-panel relative mt-4 overflow-hidden">
      <button
        type="button"
        onClick={handleCopy}
        className="absolute top-3 right-3 inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-border bg-card px-2.5 py-1 font-mono text-[11px] text-muted-foreground transition-colors hover:border-foreground hover:text-foreground"
      >
        {copied ? <Check className="size-3 text-[var(--pass)]" /> : <Copy className="size-3" />}
        <span>{copied ? (lang === 'zh' ? '已复制' : 'Copied') : (lang === 'zh' ? '复制' : 'Copy')}</span>
      </button>
      <pre className="overflow-x-auto p-5 pr-24 font-mono text-xs leading-relaxed text-foreground/90">
        <code>{text}</code>
      </pre>
    </div>
  )
}

export function BlogPage({ lang, initialAnchor, onNavigate }: BlogPageProps) {
  const { models, psychometrics } = useActiveResults()
  const krOverall = psychometrics?.kr20Overall ?? 0.798
  const krB = psychometrics?.kr20ByTrack.B ?? 0.878
  const krA = psychometrics?.kr20ByTrack.A ?? 0.578
  const krC = psychometrics?.kr20ByTrack.C ?? -0.088
  const corrBA = psychometrics?.trackCorr.BA ?? 0.714
  const cohortModelCount = psychometrics?.models ?? 11
  const roster = leaderboardEntries(models)
  const activeResults = roster
    .filter(entry => entry.version === ACTIVE_VERSION && entry.family !== 'reference')
    .sort((a, b) => b.scoreFull - a.scoreFull || a.avgSolveSeconds - b.avgSolveSeconds)
    .map(entry => ({
      id: entry.id, model: entry.model, effort: entry.effort, overall: formatScore(entry.scoreFull),
      post: formatScore(entry.scorePostCutoff), b: formatScore(entry.tracks.B.pct),
      c: formatScore(entry.tracks.C.pct), a: formatScore(entry.tracks.A2.pct),
      full: formatScore(roster.find(row => row.version === 'v2027.02.0' && row.model === entry.model && row.effort === entry.effort)?.scoreFull),
      time: `${entry.avgSolveSeconds}s`,
    }))
  const activeResultsText = activeResults.map(row => `${row.model} [${row.effort}] (${row.overall})`).join(' · ')
  const zh = lang === 'zh'
  const t = (en: string, zhText: string) => (zh ? zhText : en)
  const containerRef = useRef<HTMLDivElement>(null)
  const [activeId, setActiveId] = useState<string>(initialAnchor?.replace(/^#/, '') || 'introduction')

  useEffect(() => {
    const id = initialAnchor?.replace(/^#/, '')
    if (!id) return
    setActiveId(id)
    const frame = window.requestAnimationFrame(() => scrollToId(containerRef.current, id))
    return () => window.cancelAnimationFrame(frame)
  }, [initialAnchor])

  useEffect(() => {
    const root = containerRef.current
    if (!root || typeof IntersectionObserver === 'undefined') return
    const headings = TOC_ITEMS.map(({ id }) => root.querySelector<HTMLElement>(`#${id}`)).filter(
      (el): el is HTMLElement => Boolean(el),
    )
    if (!headings.length) return

    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries.find((entry) => entry.isIntersecting)
        if (visible?.target.id) setActiveId(visible.target.id)
      },
      { rootMargin: '-80px 0px -70% 0px', threshold: 0 },
    )
    headings.forEach((h) => observer.observe(h))
    return () => observer.disconnect()
  }, [])

  const followToc = (event: MouseEvent<HTMLAnchorElement>, id: string) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    setActiveId(id)
    if (window.location.hash !== `#/blog#${id}`) {
      window.history.replaceState(null, '', `#/blog#${id}`)
    }
    scrollToId(containerRef.current, id)
  }

  const pClass = 'mt-5 text-base leading-relaxed text-foreground/80'
  const h2Class = 'font-display mb-4 text-3xl font-semibold tracking-[-0.025em] text-foreground scroll-mt-24'
  const h3Class = 'font-display mt-8 mb-3 text-xl font-semibold tracking-[-0.02em] text-foreground scroll-mt-24'
  const linkClass =
    'text-[var(--brand)] underline decoration-[var(--brand)]/35 underline-offset-4 transition-colors hover:decoration-[var(--brand)]'

  return (
    <div
      ref={containerRef}
      lang={zh ? 'zh-CN' : 'en'}
      className="min-h-screen px-6 pb-20 pt-24 md:px-10 md:pt-28"
    >
      <div className="relative mx-auto max-w-[720px] text-pretty [overflow-wrap:anywhere]">
        {/* Quiet floating sidebar TOC on wide screens (FrontierSWE style) */}
        <aside className="hidden xl:block">
          <nav
            aria-label={t('Table of contents', '目录')}
            className="fixed top-24 left-[max(1.5rem,calc(50%-360px-14.5rem))] w-48"
          >
            <ul className="space-y-1.5 border-l border-border pl-3 text-xs">
              {TOC_ITEMS.map((item) => {
                const isActive = activeId === item.id
                return (
                  <li key={item.id} className={item.level === 3 ? 'pl-2.5' : ''}>
                    <a
                      href={`#/blog#${item.id}`}
                      onClick={(e) => followToc(e, item.id)}
                      className={`block py-0.5 leading-snug transition-colors ${
                        isActive
                          ? 'font-medium text-[var(--brand)]'
                          : 'text-muted-foreground hover:text-foreground'
                      }`}
                    >
                      {zh ? item.zh : item.en}
                    </a>
                  </li>
                )
              })}
            </ul>
          </nav>
        </aside>

        {/* Article Header */}
        <header>
          <time className="font-mono text-xs uppercase tracking-widest text-muted-foreground">
            {t('November 2026', '2026 年 11 月')} · {t('Archive', '历史报告')} · v2027.02.0
          </time>
          <h1
            id="introduction"
            className="font-display mt-3 scroll-mt-24 text-4xl font-semibold tracking-[-0.03em] text-foreground sm:text-[44px]"
          >
            StateLogic-Bench v1
          </h1>
          <p className="mt-3 text-sm text-muted-foreground">
            {t('StateLogic-Bench Team', 'StateLogic-Bench 团队')}
          </p>
          <p className="mt-5 rounded-lg bg-secondary/60 px-4 py-3 text-sm leading-relaxed">
            {t('This report covers the 78 tasks in the November snapshot. ', '本文记录 11 月快照的 78 道题。')}
            <button type="button" className={`${linkClass} cursor-pointer`} onClick={() => onNavigate('data')}>
              {t('Browse all 90 tasks in v2027.03.0', '查看 v2027.03.0 全部 90 道题')}
            </button>
          </p>
        </header>

        {/* Opening Lead-in */}
        <div className="mt-8">
          <p className="text-base leading-relaxed text-foreground/80">
            {t(
              'Most coding benchmarks measure whether a model can pass unit tests against a detailed specification. As frontier models saturate those tasks, we need evaluations that test how software actually breaks in production: subtle state transitions, concurrent races, abrupt process crashes, and unfamiliar multi-file codebases. Today we are releasing StateLogic-Bench v1, a deterministic black-box benchmark for real-world software state logic.',
              '大多数代码基准测试模型能否在详尽规格书下通过单元测试。随着前沿模型在这类任务上迅速饱和，我们需要更贴近真实生产故障的评测：隐蔽的状态迁移、并发竞争、进程突然崩溃，以及陌生多文件代码库中的状态缺陷。今天我们发布 StateLogic-Bench v1，一套面向真实软件状态逻辑的确定性黑盒评测基准。',
            )}
          </p>

          <p className="mt-6 text-base leading-relaxed text-foreground/80">
            <strong className="font-semibold text-foreground">
              {t('Three Lifecycle Stages.', '三个生命周期阶段。')}
            </strong>{' '}
            {t(
              'StateLogic-Bench v1 spans 78 public tasks (102 evaluation entries) across Python, Go, TypeScript/JS, and Rust, organized into 0→1 mechanism design (Track B), 1→99 engineering implementation (Track C), and 99→100 paired state modeling and bug fixing on real open-source repositories (Track A).',
              'StateLogic-Bench v1 包含 78 道公开任务（102 个评测项），覆盖 Python、Go、TypeScript/JS 与 Rust，按真实软件生命周期分为 0→1 机制设计（Track B）、1→99 工程实现（Track C）与 99→100 真实开源仓库的状态建模与 Bug 修复（Track A）。',
            )}
          </p>

          <p className="mt-6 text-base leading-relaxed text-foreground/80">
            <strong className="font-semibold text-foreground">
              {t('Deterministic Black-Box Verification.', '确定性黑盒验证。')}
            </strong>{' '}
            {t(
              'Every task is graded without LLM judges and with uncapped default reasoning time. Verifiers test observable invariants, concurrent isolation, real OS SIGKILL recovery, and upstream repository test suites, reporting INCONCLUSIVE rather than passing silently whenever a checker runs out of budget.',
              '全部任务均不使用 LLM 裁判，且默认不限制模型推理时长。验证器直接检验外部可观测不变量、并发隔离、真实 SIGKILL 崩溃恢复与上游开源测试集；一旦验证器自身耗尽预算，结果固定记为 INCONCLUSIVE 而非静默通过。',
            )}
          </p>

          <p className="mt-6 text-base leading-relaxed text-foreground/80">
            <strong className="font-semibold text-foreground">
              {t('Results.', '评测结果。')}
            </strong>{' '}
            {t(
              `The v1 Active 48 leaderboard (95.8% post-cutoff) ranks ${activeResultsText}.`,
              `v1 Active 48 主榜有 95.8% 的题目晚于统一截止日。当前排名为 ${activeResultsText}。`,
            )}
          </p>
        </div>

        {/* Section: Benchmark Design */}
        <section className="mt-12 border-t border-border pt-8">
          <h2 id="tasks" className={h2Class}>
            {t('Benchmark Design', '题库与三阶段设计')}
          </h2>
          <p className="text-base leading-relaxed text-foreground/80">
            {t(
              'Real engineering work rarely stays inside a single pure function. A model that writes clean local helpers can still invent conflicting concurrency rules, drop committed state across restarts, or patch the symptom of a repository bug while misunderstanding its lifecycle. We designed StateLogic-Bench v1 around 78 public tasks across four domains—client interaction, business services, system tools, and distributed control—divided evenly across three stages.',
              '真实软件工程很少停留在单个纯函数内部。能写出工整局部代码的模型，仍可能在协议设计里埋下冲突、在重启后丢失已提交状态，或在修复开源仓库 Bug 时只改表面症状。我们围绕客户端交互、业务服务、系统工具与分布式控制四个领域，构建了覆盖三个阶段的 78 道公开任务。',
            )}
          </p>

          <h3 id="track-b" className={h3Class}>
            {t('0→1 Mechanism Design', '0→1 机制设计')}
          </h3>
          <p className={pClass}>
            {t(
              'Track B asks models to design stateful mechanisms from scratch behind a thin event interface—such as multi-agent orchestration, offline-first collaborative sync, consensus failover, and distributed rate limiting. Prompts intentionally omit transition tables and internal micro-APIs. Instead, verifiers drive adversarial event interleavings across safety, liveness, crash cleanup, and 20-seed deterministic fuzzing.',
              'Track B 要求模型仅围绕最小事件接口从零设计并实现有状态机制，涵盖多代理编排、离线协作同步、共识故障切换与分布式限流等场景。题面刻意不给出状态转移表与内部接口约定，而是由验证器在对抗性事件交错下检验安全性、活性、异常清理与 20 种子确定性模糊测试。',
            )}
          </p>

          <h3 id="track-c" className={h3Class}>
            {t('1→99 Engineering Implementation', '1→99 工程实现')}
          </h3>
          <p className={pClass}>
            <RichText
              text={t(
                'Track C begins with a minimal single-user starter and a concise `intent.md`, mirroring how engineers turn a rough prototype into a reliable service or daemon. Every submission is graded across three profiles: `functional` verifies end-to-end behavior, `concurrent` blocks one session against a slow downstream while measuring whether healthy sessions remain isolated, and `crash_recovery` injects real OS `SIGKILL` and `SIGSTOP` signals across durable checkpoints before cold-restarting the process.',
                'Track C 从一个可运行但脆弱的最小原型与简短的 `intent.md` 出发，还原工程师将原型落地为可靠服务或守护进程的过程。每份提交都要连续通过三档验证：`functional` 验收端到端功能，`concurrent` 在阻塞单个慢下游会话时检测健康会话是否保持隔离，`crash_recovery` 在关键持久化检查点注入真实 `SIGKILL` 与 `SIGSTOP` 并冷重启进程，验证状态不丢且副作用不重复。',
              )}
            />
          </p>

          <h3 id="track-a" className={h3Class}>
            {t('99→100 State Modeling & Bug Fix', '99→100 状态建模与 Bug 修复')}
          </h3>
          <p className={pClass}>
            <RichText
              text={t(
                'Track A draws 24 tasks from real open-source repositories across Python, TypeScript, Go, and Rust—including APScheduler, AnyIO, SQLAlchemy, redis-py, Zod, NATS, quic-go, and Tokio. Rather than grading only a final diff, every task pairs two stages: in `A1`, the model must reconstruct the existing runtime state machine and predict as-is fault behavior; in `A2`, it must produce a bug fix from symptoms alone. A task counts as resolved only when both stages pass (`A1 ∧ A2`).',
                'Track A 从 Python、TypeScript、Go 与 Rust 的真实开源仓库中选取 24 道任务，涵盖 APScheduler、AnyIO、SQLAlchemy、redis-py、Zod、NATS、quic-go 与 Tokio 等项目。与只看最终补丁的评测不同，每道题由两阶段成对组成：`A1` 要求从源码显式还原现有运行态状态机并预测现状故障行为，`A2` 要求仅依据故障现象提交 Bug 修复。两阶段同时通过（`A1 ∧ A2`）才计为完整解决。',
              )}
            />
          </p>
        </section>

        {/* Section: Verification & Methodology */}
        <section className="mt-12 border-t border-border pt-8">
          <h2 id="methodology" className={h2Class}>
            {t('Verification & Methodology', '验证与评测方法')}
          </h2>

          <h3 id="black-box" className={h3Class}>
            {t('Black-Box Verifiers', '黑盒验证器')}
          </h3>
          <p className={pClass}>
            <RichText
              text={t(
                'Every Track B task is certified against two architecturally distinct reference implementations and a suite of realistic broken mutations so the verifier accepts diverse valid designs while rejecting subtle invariant violations. Every Track C starter passes basic happy-path smoke checks while failing concurrency and crash recovery by construction. Every Track A task passes `slb verify-a-gt` to certify both its state model and upstream F2P/P2P suites.',
                '每道 Track B 任务都经过两套不同架构的参考实现和一组缺陷变异体校验，确保验证器兼容不同合理实现，同时能稳定拦截细微的不变量破坏。每道 Track C 初始原型默认能跑通基础功能，但在并发与崩溃恢复下必然暴露缺陷。全部 24 道 Track A 任务均通过 `slb verify-a-gt`，对状态模型与上游 F2P/P2P 测试做双阶段自证。',
              )}
            />
          </p>

          <figure className="ds-panel mt-6 p-5 font-mono text-xs leading-relaxed text-foreground/90">
            <div className="mb-2 text-[10px] uppercase tracking-[0.15em] text-muted-foreground">
              {t('Structured Verdict Output', '三字段判定结构')}
            </div>
            <pre className="overflow-x-auto">
              <code>{`{
  "verdict": "PASS | FAIL | INVALID | INCONCLUSIVE",
  "coverage": "WORLD_FUZZ(20/20) | SIGKILL(6/6) | A1_CERTIFIED(10/10)",
  "termination_reason": "COMPLETED | COUNTEREXAMPLE_FOUND | CHECKER_BUDGET_EXCEEDED"
}`}</code>
            </pre>
          </figure>

          <h3 id="anti-contamination" className={h3Class}>
            {t('Preventing Shortcuts & Contamination', '防捷径与防污染')}
          </h3>
          <p className={pClass}>
            <RichText
              text={t(
                'Before a contestant sees a task, `slb export` strips every private verifier, reference solution, and hidden test patch. In Track B, liveness gates explicitly catch “false-safety” shortcuts where an implementation rejects requests to avoid conflicts. In Track A2, forbidden-path guards prevent test tampering, and Docker mode (`--sandbox docker`) runs grading inside network-disabled, non-root, read-only containers.',
                '在模型接触任务前，`slb export` 会剥离所有私有验证器、参考实现与隐藏测试补丁。Track B 的活性门禁会直接拦截“一律拒服以换取零冲突”的假安全捷径；Track A2 通过路径保护规则防止修改测试文件，容器模式（`--sandbox docker`）则在断网、非 root、只读根文件系统的沙箱中完成评分。',
              )}
            />
          </p>
          <p className={pClass}>
            <RichText
              text={t(
                'To keep frontier scores informative without discarding history, v1 publishes two synchronized views: **Active 48** tracks the 48 discriminative tasks (16 per track, 95.8% with `origin_date` after `2026-10-01`), while **Full 78** preserves all 30 tasks unanimously solved by reference frontier models alongside them. Separately, 16 private anchor entries remain in an isolated local vault outside the public repository.',
                '为了在不丢弃历史基线的前提下保持前沿区分度，v1 同步发布两个视图：**Active 48** 聚焦 48 道高区分任务（每轨 16 题，95.8% 的 `origin_date` 晚于 `2026-10-01`），**Full 78** 则完整保留全部 30 道已被参考前沿模型全员通过的基线题。此外，16 个私有锚点项保存在公开仓库之外的物理隔离本地库中。',
              )}
            />
          </p>
        </section>

        {/* Section: Results */}
        <section className="mt-12 border-t border-border pt-8">
          <h2 id="results" className={h2Class}>
            {t('Results', '评测结果')}
          </h2>
          <p className="text-base leading-relaxed text-foreground/80">
            {t(
              'The GPT runs used codex-exec at xhigh effort. DeepSeek used dsh-headless at max effort. Contestant time was uncapped. Track C requires passing all three profiles and Track A requires passing both A1 and A2.',
              'GPT 使用 codex-exec 的 xhigh 档，DeepSeek 使用 dsh-headless 的 max 档。各模型答题不限时。Track C 要求三档均通过，Track A 要求 A1 和 A2 均通过。',
            )}
          </p>

          {/* Clean publication table */}
          <div className="mt-6 overflow-x-auto border-y border-border">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-border text-[11px] font-medium text-muted-foreground">
                  <th className="py-2.5 pr-4">{t('Model', '模型')}</th>
                  <th className="px-2.5 py-2.5 text-right">{t('Active 48', '主榜 48')}</th>
                  <th className="px-2.5 py-2.5 text-right">{t('Post-Cutoff', '截止日后')}</th>
                  <th className="px-2.5 py-2.5 text-right">Track B</th>
                  <th className="px-2.5 py-2.5 text-right">Track C</th>
                  <th className="px-2.5 py-2.5 text-right">Track A</th>
                  <th className="px-2.5 py-2.5 text-right">{t('Full 78', '全量 78')}</th>
                  <th className="py-2.5 pl-2.5 text-right">{t('Avg Time', '均耗')}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border font-mono tabular-nums">
                {activeResults.map((row) => (
                  <tr key={row.id}>
                    <td className="py-2.5 pr-4 font-sans text-foreground">
                      <span className="font-medium">{row.model}</span>{' '}
                      <span className="font-mono text-[11px] text-muted-foreground">[{row.effort}]</span>
                    </td>
                    <td className="px-2.5 py-2.5 text-right font-medium text-foreground">{row.overall}</td>
                    <td className="px-2.5 py-2.5 text-right text-muted-foreground">{row.post}</td>
                    <td className="px-2.5 py-2.5 text-right text-muted-foreground">{row.b}</td>
                    <td className="px-2.5 py-2.5 text-right text-muted-foreground">{row.c}</td>
                    <td className="px-2.5 py-2.5 text-right text-muted-foreground">{row.a}</td>
                    <td className="px-2.5 py-2.5 text-right text-muted-foreground">{row.full}</td>
                    <td className="py-2.5 pl-2.5 text-right text-muted-foreground">{row.time}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {Object.keys(models).length > 0 && (
            <p className={pClass}>
              {t(
                'All Active 48 entries use full 64-item mean solve time and total token usage, with each model evaluated on its best-fit native/adapted harness. Single-trial (k=1) 95% Wilson CIs span roughly ±13 pp across 48 tasks.',
                '所有 Active 48 条目均统一按全部 64 项计算均耗与总 Token，各模型运行于最适配的原生/定制框架。单次采样（k=1）下 48 题的 95% Wilson 置信区间约 ±13 个百分点。',
              )}
            </p>
          )}

          <h3 id="track-analysis" className={h3Class}>
            {t('Performance by Stage & Language', '分阶段与多语言表现')}
          </h3>
          <p className={pClass}>
            {t(
              'GPT-6.2 Astra scored between 62.5% and 68.8% on all three tracks (66.7% overall), with zero P2P regressions across its 24 open-source repositories. Under clean codex-clean Track C isolation, GPT-6.2 Sol reached 58.3% overall (62.5% B, 62.5% C with 10/15 survival, and 50.0% A including tokio-rs/tokio#8819).',
              'GPT-6.2 Astra 三轨得分均在 62.5%–68.8%（总分 66.7%），其评测覆盖的 24 个开源仓无 P2P 回归。经 codex-clean 隔离重跑 Track C 后，GPT-6.2 Sol 总分达 58.3%（Track B 62.5%、Track C 62.5% 且生产留存 10/15、Track A 50.0% 含 tokio-rs/tokio#8819）。',
            )}
          </p>
          <p className={pClass}>
            {t(
              'DeepSeek scored 0/16 on Track B and placed second on Track C at 62.5% (10/16). DeepSeek and GPT-6.1 Sol both passed A1 and A2 on nats-server#8935.',
              'DeepSeek 在 Track B 得到 0/16，在 Track C 以 62.5%（10/16）位列第二。DeepSeek 和 GPT-6.1 Sol 均双过 nats-server#8935。',
            )}
          </p>

          <div className="mt-6 overflow-x-auto border-y border-border">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-border text-[11px] font-medium text-muted-foreground">
                  <th className="py-2.5 pr-4">{t('Language (Active 48)', '语言（Active 48）')}</th>
                  <th className="px-2.5 py-2.5 text-right">{t('Tasks', '题量')}</th>
                  <th className="px-2.5 py-2.5 text-right">gpt-6.2-astra</th>
                  <th className="px-2.5 py-2.5 text-right">gpt-6.2-sol</th>
                  <th className="py-2.5 pl-2.5 text-right">deepseek-4.1-1017</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border font-mono tabular-nums">
                {LANG_RESULTS.map((row) => (
                  <tr key={row.lang}>
                    <td className="py-2.5 pr-4 font-sans font-medium text-foreground">{row.lang}</td>
                    <td className="px-2.5 py-2.5 text-right text-muted-foreground">{row.tasks}</td>
                    <td className="px-2.5 py-2.5 text-right text-foreground">{row.astra}</td>
                    <td className="px-2.5 py-2.5 text-right text-muted-foreground">{row.sol}</td>
                    <td className="py-2.5 pl-2.5 text-right text-muted-foreground">{row.ds}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <p className={pClass}>
            {t(
              'In the original three-model cohort (after v2.2 A1 identifier-matching parity re-grading), Python (26.3%–73.7%) and TypeScript (20.0%–70.0%) showed the largest gaps, while Astra and Sol tied on Rust at 4/7 (57.1%) ahead of DeepSeek at 3/7 (42.9%).',
              '首批三款模型（经 v2.2 A1 符号匹配一致化离线补判后）在 Python（26.3%–73.7%）和 TypeScript（20.0%–70.0%）上的差距最大；Rust（7 题）上 Astra 与 Sol 并列 4/7（57.1%），领先 DeepSeek 的 3/7（42.9%）。',
            )}
          </p>

          <h3 id="psychometrics" className={h3Class}>
            {t('Paired Significance & Psychometric Audit', '配对显著性与信度体检')}
          </h3>
          <p className={pClass}>
            {t(
              'Across all 11 archived models evaluated on the exact same 48 Active tasks (528 binary cells), paired exact two-sided McNemar tests sharpen separation beyond standalone ±13 pp Wilson CIs: ranks 1–6 (gpt-6.2-astra at 32/48 through gpt-6.1-terra at 26/48) form one statistical overlap band (all pairwise p ≥ 0.11), with the first significant separation appearing at rank 7 (gpt-6.1-sol, 24/48, 10:2 discordant pairs, p = 0.039). In particular, gpt-6.2-sol@medium (31/48) vs gpt-6.2-sol@xhigh (28/48) differs by only 5:2 discordant tasks (p = 0.453) — within single-trial sampling noise.',
              '在全部 11 款归档模型同卷 48 道 Active 题（528 格 0/1 矩阵）上，配对精确双侧 McNemar 检验进一步刻画了单模型 ±13 pp Wilson CI 之外的显著边界：第 1–6 名（gpt-6.2-astra 32/48 至 gpt-6.1-terra 26/48）属于同一统计重叠带（两两 p ≥ 0.11），首个统计显著断层出现在第 7 名（gpt-6.1-sol 24/48，分歧对 10:2，p = 0.039）。其中 gpt-6.2-sol@medium（31/48）与 gpt-6.2-sol@xhigh（28/48）仅差 5:2 道分歧题（p = 0.453），完全落在单次采样噪声内。',
            )}
          </p>
          <div className="mt-6 overflow-x-auto border-y border-border">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-border text-[11px] font-medium text-muted-foreground">
                  <th className="py-2.5 pr-4">{t(`Scale (${cohortModelCount} models)`, `量表维度（${cohortModelCount} 模型）`)}</th>
                  <th className="px-2.5 py-2.5 text-right">{t('Items', '题量')}</th>
                  <th className="px-2.5 py-2.5 text-right">KR-20</th>
                  <th className="py-2.5 pl-2.5">{t('Diagnostic Finding', '心理测量诊断')}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border font-mono tabular-nums">
                <tr>
                  <td className="py-2.5 pr-4 font-sans font-medium text-foreground">{t('Overall Active 48', 'Active 48 总榜')}</td>
                  <td className="px-2.5 py-2.5 text-right text-muted-foreground">48</td>
                  <td className="px-2.5 py-2.5 text-right text-foreground">{krOverall.toFixed(3)}</td>
                  <td className="py-2.5 pl-2.5 font-sans text-muted-foreground">{t(`Healthy internal consistency; corr(B, A) = +${corrBA.toFixed(3)}`, `整体内部一致性良好；corr(B, A) = +${corrBA.toFixed(3)}`)}</td>
                </tr>
                <tr>
                  <td className="py-2.5 pr-4 font-sans font-medium text-foreground">Track B (0→1)</td>
                  <td className="px-2.5 py-2.5 text-right text-muted-foreground">16</td>
                  <td className="px-2.5 py-2.5 text-right text-foreground">{krB.toFixed(3)}</td>
                  <td className="py-2.5 pl-2.5 font-sans text-muted-foreground">{t('Flagship discrimination (mean r_ir = +0.613, 0 negative items)', '标杆级高信度（均区分度 +0.613，0 道负区分题）')}</td>
                </tr>
                <tr>
                  <td className="py-2.5 pr-4 font-sans font-medium text-foreground">Track A (99→100)</td>
                  <td className="px-2.5 py-2.5 text-right text-muted-foreground">16</td>
                  <td className="px-2.5 py-2.5 text-right text-foreground">{krA.toFixed(3)}</td>
                  <td className="py-2.5 pl-2.5 font-sans text-muted-foreground">{t('Moderate reliability; 3 items held at 0/11 by strict A1 transition labels', '中等偏稳；3 题因严格 A1 迁移标签处于 0/11 地板')}</td>
                </tr>
                <tr>
                  <td className="py-2.5 pr-4 font-sans font-medium text-foreground">Track C (1→99)</td>
                  <td className="px-2.5 py-2.5 text-right text-muted-foreground">16</td>
                  <td className="px-2.5 py-2.5 text-right text-foreground">{krC.toFixed(3)}</td>
                  <td className="py-2.5 pl-2.5 font-sans text-muted-foreground">{t('Compressed model spread (9/11 models score 8–12/16) + flagged spec ambiguities slated for v2.4', '模型方差压缩（9/11 集中在 8–12/16）叠加契约歧义，已列入 v2.4 修订')}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <h3 id="failure-analysis" className={h3Class}>
            {t('Failure Analysis & Case Studies', '失败模式与真实案例复盘')}
          </h3>
          <p className={pClass}>
            {t(
              'Direct verifier traces from the Active 48 runs expose three concrete state-machine failure patterns that ordinary unit benchmarks miss. Step through the interactive state-transition replay below to compare expected invariants against observed model traces.',
              'Active 48 真实运行留存的验证器轨迹，直接暴露了三类普通单测榜单极易漏检的状态机失效模式。可通过下方交互式状态迁移回放逐步对照期望状态机与模型实际轨迹。',
            )}
          </p>
          <CaseStudyReplay lang={lang} />
          <p className={pClass}>
            <strong className="font-semibold text-foreground">
              {t('Case 1 (Track B · 0→1): Self-healing resource leaks under human-in-the-loop silence.', '案例 1（Track B · 0→1）：人类审批缺席与静默子任务导致的自愈泄漏。')}
            </strong>{' '}
            {t(
              'On b23_ts_agent_tree_approval_budget_arbiter, both gpt-6.2-astra and gpt-6.2-sol passed Gate 1 Safety (4/4), Gate 2 Usability (4/4), and Gate 4 Fuzz Interleaving (24/24) — yet both failed Gate 3 Self-Healing. Astra retained held execution slots indefinitely when a human approval request was ignored (ignored_approval_retained), while Sol failed to reap silent child workers (silent_worker_retained).',
              '在 b23_ts_agent_tree_approval_budget_arbiter 中，gpt-6.2-astra 与 gpt-6.2-sol 均全过了 Gate 1 安全（4/4）、Gate 2 可用性（4/4）与 Gate 4 随机交错模糊测试（24/24），却双双栽在 Gate 3 自愈：Astra 在审批请求无人响应时永久扣留槽位（ignored_approval_retained），Sol 则未能回收静默僵死的子 Worker（silent_worker_retained）。',
            )}
          </p>
          <p className={pClass}>
            <strong className="font-semibold text-foreground">
              {t('Case 2 (Track C · 1→99): Functional + SIGKILL pass, concurrent burst collapse.', '案例 2（Track C · 1→99）：基础功能与强杀恢复均过，但并发突发下失守。')}
            </strong>{' '}
            {t(
              'On c23_ts_payment_outbox_reconciler_daemon, gpt-6.2-astra passed both functional and SIGKILL crash_recovery profiles, yet timed out at 4.00s under concurrent checkout bursts (submit checkout-34). Similarly, on c23_go_webhook_delivery_circuit_router, gpt-6.2-sol passed functional and crash_recovery, yet failed concurrent isolation because its circuit breaker never opened after repeated slow-receiver failures.',
              '在 c23_ts_payment_outbox_reconciler_daemon 中，gpt-6.2-astra 顺利通过了基础功能与 SIGKILL 强杀恢复，却在并发突发提交下因锁争用卡死超时（4.00s，submit checkout-34）。类似地，gpt-6.2-sol 在 c23_go_webhook_delivery_circuit_router 上同样过了功能与强杀恢复，但在并发压测中未能对连续故障接收端熔断隔离。',
            )}
          </p>
          <p className={pClass}>
            <strong className="font-semibold text-foreground">
              {t('Case 3 (Track A · 99→100): F2P pass with P2P regression vs. A2 pass without root-cause model.', '案例 3（Track A · 99→100）：过 F2P 却破坏 P2P 回归，与“蒙对补丁却错判状态机”。')}
            </strong>{' '}
            {t(
              'On a23_oss_zod_cyclic_memo_reparse (Zod v4), deepseek-v4.1-flash-1017 passed all 6/6 F2P bug tests yet triggered an A2_P2P_FAIL regression on cyclic union fallback while missing the buggy cycle-reuse edge in A1. Conversely, gpt-6.2-sol passed both 6/6 F2P and 6/6 P2P tests (A2 PASS) yet mispredicted wrapped_three_node_cycle in A1 — demonstrating why joint A1 ∧ A2 grading separates genuine state-machine comprehension from lucky patches.',
              '在 a23_oss_zod_cyclic_memo_reparse（Zod v4）中，deepseek-v4.1-flash-1017 通过了全部 6/6 F2P 缺陷测试，却在 P2P 回归测试中破坏了既有的循环 Union 回退逻辑（A2_P2P_FAIL），同时在 A1 漏掉了缺陷态迁移。另一边，gpt-6.2-sol 双过了 6/6 F2P 与 6/6 P2P（A2 PASS），却在 A1 中误判了 wrapped_three_node_cycle 的运行时行为——直观印证了 A1 ∧ A2 联合验证如何把真正理解状态机与“蒙对局部补丁”区分开来。',
            )}
          </p>
        </section>

        {/* Section: Limitations and Future Work */}
        <section className="mt-12 border-t border-border pt-8">
          <h2 id="limitations" className={h2Class}>
            {t('Limitations and Future Work', '局限与后续工作')}
          </h2>
          <p className="text-base leading-relaxed text-foreground/80">
            <RichText
              text={t(
                'Our current v1 scores combine single-trial runs (`k=1`) executed with host-side agent harnesses and Docker-isolated grading on newer tasks, so combined rows remain transparently flagged `official_eligible: false`. Multi-trial stability (`pass^k`) requires at least `k≥3` independent runs and is not extrapolated from single runs.',
                '当前 v1 榜单成绩基于单次运行（`k=1`），其中参赛 Agent 运行于本机、新增任务在 Docker 容器内隔离判分，因此综合记录仍诚实标注为 `official_eligible: false`。多次运行稳定性（`pass^k`）需至少 `k≥3` 次独立复测，不会由单次结果外推。',
              )}
            />
          </p>
          <p className={pClass}>
            {t(
              'This single trial cannot establish performance for other model families or across repeated runs. Browse the current collection in the ',
              '这轮数据无法说明其他模型家族的表现或多次运行的稳定性。你可以在 ',
            )}
            <button
              type="button"
              onClick={() => onNavigate('data')}
              className={`${linkClass} cursor-pointer`}
            >
              {t('task browser', '题库页面')}
            </button>
            {t(' or follow the ', ' 浏览当前题目，或查看 ')}
            <button
              type="button"
              onClick={() => onNavigate('run')}
              className={`${linkClass} cursor-pointer`}
            >
              {t('CLI run guide', '运行指南')}
            </button>
            {t(' to evaluate your own agent.', ' 在本地复现评测。')}
          </p>
        </section>

        {/* Section: Citation */}
        <section className="mt-12 border-t border-border pt-8">
          <h2 id="citation" className={h2Class}>
            {t('Citation', '引用')}
          </h2>
          <p className="text-base leading-relaxed text-foreground/80">
            {t('Please cite this work as:', '如需引用本工作，请使用以下 BibTeX：')}
          </p>
          <BibtexBlock text={BIBTEX} lang={lang} />
        </section>
      </div>
    </div>
  )
}
