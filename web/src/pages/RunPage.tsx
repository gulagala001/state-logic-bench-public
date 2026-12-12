import { useEffect, useId, useState } from 'react'
import type { MouseEvent, ReactNode } from 'react'
import { RichText } from '../components/RichText'
import { SegmentedControl } from '../components/LeaderboardSection'
import { CopyButton } from '../components/TaskDrawer'
import { PROJECT_URL } from '../data/i18n'
import type { Lang } from '../types'

const sections = [
  { id: 'quickstart', en: 'Quickstart', zh: '快速上手' },
  { id: 'export-grade', en: 'Export & Grade', zh: '单题导出与评测' },
  { id: 'suite-runner', en: 'Suite Runner', zh: '整套批量运行' },
  { id: 'docker-isolation', en: 'Docker Isolation', zh: 'Docker 隔离评测' },
  { id: 'verdicts-snapshots', en: 'Verdicts & Snapshots', zh: '判定与快照汇总' },
  { id: 'candidate', en: 'v3.1 candidate panel', zh: 'v3.1 候选题' },
] as const

type SectionId = (typeof sections)[number]['id']

const quickstart = String.raw`git clone ${PROJECT_URL}.git slb && cd slb &&
uv sync --frozen &&
task=examples/tasks_v3_1/c31_py_workspace_change_review &&
uv run --frozen slb grade --task "$task" --track C --profile functional \
  --candidate "$task/reference_a" --fail-on-non-pass`

const graderImage = 'docker build -f docker/Dockerfile.multilang -t slb-multilang:2027 .'

const trackB = String.raw`task=examples/tasks_v3_0/b30_py_async_agent_tool_approval_loop
uv run slb export --task "$task" --track B --out ../bench-eval-vault/examples/b
uv run slb grade --task "$task" --track B --sandbox docker \
  --candidate "$task/reference_a.py" --out ../bench-eval-vault/examples/b.json`

const trackC = String.raw`task=examples/tasks_v3_0/c30_py_fastapi_agent_approval_gateway
uv run slb export --task "$task" --track C --out ../bench-eval-vault/examples/c
for profile in functional concurrent crash_recovery; do
  uv run slb grade --task "$task" --track C --profile "$profile" --sandbox docker \
    --candidate "$task/reference_a" --out "../bench-eval-vault/examples/c-$profile.json"
done`

const trackA = String.raw`task=examples/tasks_v3_0/a30_oss_redis_async_cluster_smigrated_reset
uv run slb export --task "$task" --track A1 --out ../bench-eval-vault/examples/a1
uv run slb export --task "$task" --track A2 --out ../bench-eval-vault/examples/a2
uv run slb verify-a-gt --task "$task" --sandbox docker
uv run slb grade --task "$task" --track A2 --sandbox docker \
  --candidate "$task/ground_truth.patch" --out ../bench-eval-vault/examples/a2.json`

const suites = {
  delta: { dir: 'examples/tasks_v3_0', snapshot: 'v2027.03.0_delta', tasks: 12, answers: 17, reports: 27 },
  active: { dir: 'examples', snapshot: 'v2027.03.0', tasks: 48, answers: 64, reports: 96 },
}
type Suite = keyof typeof suites

const preview = (scope: Suite) => String.raw`uv run slb run --dry-run \
  --tasks-dir ${suites[scope].dir} \
  --snapshot examples/snapshots/${suites[scope].snapshot}.public.json \
  --out ../bench-eval-vault/my-${scope} \
  --tracks B C A1 A2 --track-a-joint --track-c-joint \
  --sandbox docker --contestant-sandbox docker --require-official \
  --contestant-env OPENAI_API_KEY --model my-model --harness codex-exec \
  --contestant-cmd '["python3","/opt/slb-harnesses/codex_contestant.py","--export-dir","{export_dir}","--output","{output_path}","--track","{track}","--profile","{profile}","--sandbox","bypass"]'`

const docker = String.raw`${graderImage}
docker build --build-arg INSTALL_CODEX=1 -f docker/Dockerfile.contestant -t slb-contestant:2027 .`

const summarize = (scope: Suite) => String.raw`uv run slb summarize \
  --reports ../bench-eval-vault/my-${scope}/reports \
  --snapshot examples/snapshots/${suites[scope].snapshot}.public.json \
  --tracks B C A1 A2 --track-a-joint --track-c-joint \
  --require-content-digest --require-official --knowledge-cutoff 2026-10-01 \
  --out ../bench-eval-vault/my-${scope}/verified.json`

const budgets = [
  {
    en: 'Contestant (slb run)',
    zh: '模型解题上限（slb run）',
    seconds: '—',
    scope: 'Uncapped by default. Pass `--timeout-seconds 1800` to reproduce historical capped runs.',
    scopeZh: '默认不设单题时限；如需复现早期限时试跑，可传入 `--timeout-seconds 1800`。',
  },
  {
    en: 'Track B (0→1 Design)',
    zh: 'Track B（0→1 机制设计）',
    seconds: '45–60 s',
    scope: 'Four gates with 15 generated schedules for Python and 8 for Go.',
    scopeZh: '四项黑盒检查。Python 题使用 15 组随机交错，Go 题使用 8 组。',
  },
  {
    en: 'Track C (1→99 Engineering)',
    zh: 'Track C（1→99 工程实现）',
    seconds: '90–120 s',
    scope: 'Separate verifier budgets for functional, concurrent isolation, and SIGKILL recovery.',
    scopeZh: '功能、并发隔离与 SIGKILL 崩溃恢复三档独立计时。',
  },
  {
    en: 'Track A1 (State Modeling)',
    zh: 'Track A1（状态建模）',
    seconds: '60–360 s',
    scope: 'Check scenario predictions and execute the reproducer on three source trees.',
    scopeZh: '核对场景预测，并在三个版本的源码上执行复现测试。',
  },
  {
    en: 'Track A2 (OSS Repair)',
    zh: 'Track A2（开源修复）',
    seconds: '60–360 s',
    scope: 'Pinned upstream repository checkout with black-box F2P/P2P test suites.',
    scopeZh: '固定基线版本检出与上游 F2P/P2P 测试验证（支持本地或 Docker 沙箱）。',
  },
]

const focus = 'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-current'
const routePrefix = '#/run#'

function activeSection(): SectionId | undefined {
  const hash = window.location.hash
  return sections.find(({ id }) => hash === `${routePrefix}${id}`)?.id
}

function jumpTo(id: SectionId) {
  const heading = document.getElementById(id)
  heading?.focus({ preventScroll: true })
  heading?.scrollIntoView({ block: 'start', behavior: 'instant' })
}

function Paragraph({ text }: { text: string }) {
  return (
    <p className="text-sm leading-7 text-muted-foreground sm:text-[15px]">
      <RichText text={text} />
    </p>
  )
}

function CodeBlock({ label, text, lang }: { label: string; text: string; lang: Lang }) {
  const labelId = useId()
  return (
    <figure className="ds-panel min-w-0 overflow-hidden">
      <figcaption className="flex items-center justify-between gap-3 border-b border-border px-3 py-1.5 sm:px-4">
        <span id={labelId} className="font-mono text-xs font-medium text-muted-foreground">{label}</span>
        <CopyButton text={text} lang={lang} />
      </figcaption>
      <pre
        tabIndex={0}
        role="group"
        aria-labelledby={labelId}
        className="overflow-x-auto px-3 py-3.5 font-mono tabular-nums text-xs leading-6 text-foreground focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-current max-sm:whitespace-pre-wrap max-sm:[overflow-wrap:anywhere] sm:px-4 sm:text-[13px]"
      >
        <code>{text}</code>
      </pre>
    </figure>
  )
}

function GuideSection({ index, lang, children }: { index: number; lang: Lang; children: ReactNode }) {
  const section = sections[index]
  return (
    <section aria-labelledby={section.id} className="border-t border-border pt-6 sm:pt-8">
      <h2 id={section.id} tabIndex={-1} className={`flex scroll-mt-20 items-baseline gap-3 text-xl font-semibold tracking-tight sm:text-2xl ${focus}`}>
        <span aria-hidden="true" className="font-mono text-xs text-muted-foreground">0{index + 1}</span>
        {section[lang]}
      </h2>
      <div className="mt-4 min-w-0 space-y-4">{children}</div>
    </section>
  )
}

const panel = [
  ['c31_py_workspace_change_review', 'Undo a refactor without losing later edits', '撤销重构，保留后续编辑'],
  ['c31_go_rotating_log_relay', 'Read logs through rotation and restart', '轮转与重启时的日志续读'],
  ['c31_rs_recurring_calendar', 'Edit a recurring calendar across devices', '跨设备编辑重复日程'],
  ['c31_ts_offline_bookmark_forest', 'Reconcile offline bookmark trees', '离线书签树合并'],
  ['b31_py_agent_handoff_inbox', 'Hand off an agent conversation', '跨层代理交接与回复归属', 'reference_a.py'],
  ['b31_go_incremental_build_graph', 'Share work across incremental builds', '增量构建与共享任务取消', 'reference.go'],
  ['b31_rs_playback_queue', 'Move through a live playlist', '播放队列与预加载交接', 'references/reference_window.rs'],
  ['b31_ts_storyboard_selective_history', 'Undo one gesture on a shared canvas', '协作画板的选择性撤销', 'reference_frontier.ts'],
  ['a31_go_bubbles_timer_lifecycle', 'Bubbles · Countdown drift', 'Bubbles · 倒计时加速'],
  ['a31_py_fastapi_dependency_lifecycle', 'FastAPI · Interrupted cleanup', 'FastAPI · 清理中断'],
  ['a31_rs_ratatui_frame_damage', 'Ratatui · Stale frame contents', 'Ratatui · 跨帧残影'],
  ['a31_ts_tanstack_streamed_query_cancellation', 'TanStack Query · Late stream updates', 'TanStack Query · 流式更新串台'],
] as const

function CandidatePanel({ lang }: { lang: Lang }) {
  const [index, select] = useState(0)
  const [id, , , reference] = panel[index]
  const zh = lang === 'zh'
  const track = id[0].toUpperCase()
  const verify = track === 'A'
    ? 'uv run --frozen slb verify-a-gt --task "$task" --sandbox docker'
    : track === 'B'
      ? String.raw`uv run --frozen slb grade --task "$task" --track B --sandbox docker \
  --candidate "$task/${reference}" --fail-on-non-pass`
      : String.raw`(for profile in functional concurrent crash_recovery; do
  uv run --frozen slb grade --task "$task" --track C --profile "$profile" \
    --sandbox docker --candidate "$task/reference_a" --fail-on-non-pass || exit 1
done)`
  return <>
    <Paragraph text={zh
      ? '12 道候选题覆盖四种语言，每轨四题，与 v3 正式榜分开。以下命令只校验参考答案，不调用模型。请先在快速上手中准备仓库和评分镜像。'
      : 'These 12 research tasks span four languages, four tasks per track. They are separate from the v3 leaderboard. Set up the repository and grader image in Quickstart. The checks below run references, not models.'} />
    <div className="flex flex-wrap gap-x-5 gap-y-2 text-sm text-brand">
      <a className="hover:underline" href="#/run#quickstart">{zh ? '准备环境' : 'Quickstart'}</a>
      <a className="hover:underline" href={`${PROJECT_URL}/blob/main/docs/v31_candidates.md`}>
        {zh ? '候选研究 · 试答结果与局限' : 'Pilot results and limitations'}
      </a>
    </div>
    <label className="block text-sm font-medium">
      {zh ? '选择题目' : 'Choose a task'}
      <select value={index} onChange={event => select(Number(event.target.value))}
        className="mt-2 block w-full rounded-md border border-border bg-card p-3 text-foreground">
        {panel.map(([key, en, cn], i) => (
          <option key={key} value={i}>{key[0].toUpperCase()} · {zh ? cn : en}</option>
        ))}
      </select>
    </label>
    <CodeBlock lang={lang} label={zh ? '本地验证 · Docker' : 'Local check · Docker'} text={`task=examples/tasks_v3_1/${id}
${verify}`} />
    <Paragraph text={zh
      ? '能拒绝部分正确的实现，并不证明题目能区分模型。要看同卷配置在哪些题上出现分差，请用下方命令复核上一轮公开数据。'
      : 'Rejecting a partial implementation does not establish model discrimination. Check which shared tasks separated configurations in the previous published trial.'} />
    <CodeBlock lang={lang} label={zh ? 'v2027.03.0 · 历史数据' : 'v2027.03.0 · Historical data'} text="uv run --frozen python scripts/audit_discrimination.py" />
  </>
}

export function RunPage({ lang }: { lang: Lang }) {
  const [current, setCurrent] = useState(activeSection)
  const [scope, setScope] = useState<Suite>('delta')
  const { tasks, answers, reports } = suites[scope]
  const t = (en: string, zh: string) => (lang === 'en' ? en : zh)
  const selectSuite = (
    <SegmentedControl<Suite>
      label={t('Run and summary scope', '运行与汇总范围')}
      options={[
        { value: 'delta', label: t('New 12', '新增 12 题') },
        { value: 'active', label: t('Active 48', '滚动主榜 48') },
      ]}
      value={scope} onChange={setScope}
    />
  )

  useEffect(() => {
    function syncHash() {
      const id = activeSection()
      setCurrent(id)
      if (id) jumpTo(id)
    }
    syncHash()
    window.addEventListener('hashchange', syncHash)
    return () => window.removeEventListener('hashchange', syncHash)
  }, [])

  function handleSectionClick(event: MouseEvent<HTMLAnchorElement>, id: SectionId) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    if (activeSection() === id) {
      event.preventDefault()
      jumpTo(id)
    }
  }

  return (
    <div lang={lang === 'zh' ? 'zh-CN' : 'en'} className="mx-auto max-w-5xl px-4 pb-14 pt-24 font-sans sm:px-6 sm:pt-28 lg:grid lg:grid-cols-[200px_1fr] lg:gap-12">
      <header className="min-w-0 lg:col-start-2">
        <p className="mb-2 font-mono text-xs text-muted-foreground">{t('Run · v2027.03.0', '运行 · v2027.03.0')}</p>
        <h1 className="font-display text-[32px] leading-[1.08] font-semibold tracking-[-0.03em] text-foreground sm:text-[44px]">{t('Run StateLogic-Bench', '运行 StateLogic-Bench')}</h1>
      </header>

      <nav aria-labelledby="run-toc-title" className="my-8 min-w-0 rounded-lg border border-border bg-card px-3 py-3 lg:sticky lg:top-20 lg:col-start-1 lg:row-span-2 lg:row-start-1 lg:my-0 lg:self-start lg:rounded-none lg:border-0 lg:bg-background lg:px-0 lg:py-0">
        <p id="run-toc-title" className="mb-2 px-2 font-mono text-xs font-medium tracking-wider text-muted-foreground lg:px-3">
          {t('ON THIS PAGE', '目录')}
        </p>
        <ol className="space-y-1 lg:border-l lg:border-border">
          {sections.map(({ id, ...title }, index) => (
            <li key={id}>
              <a
                href={`${routePrefix}${id}`}
                aria-current={current === id ? 'location' : undefined}
                onClick={(event) => handleSectionClick(event, id)}
                className={`flex items-baseline gap-2 rounded-md px-2 py-2 text-sm leading-5 hover:bg-secondary hover:text-foreground lg:ml-1 lg:px-2 ${focus} ${current === id ? 'bg-secondary font-medium text-foreground' : 'text-muted-foreground'}`}
              >
                <span aria-hidden="true" className="font-mono text-[11px] tabular-nums">0{index + 1}</span>
                <span>{title[lang]}</span>
              </a>
            </li>
          ))}
        </ol>
      </nav>

      <article className="min-w-0 space-y-10 sm:space-y-12 lg:col-start-2">
        <GuideSection index={0} lang={lang}>
          <Paragraph text={t(
            'With Git and `uv`, run a trusted Python reference for a v3.1 candidate. Look for `"verdict": "PASS"`. This checks functionality only, not concurrency or recovery. No Docker, API key or model call is needed.',
            '准备 Git 和 `uv`，运行一道 v3.1 候选题自带的 Python 参考解。看到 `"verdict": "PASS"` 即表示功能验证通过，不代表并发和恢复也通过。无需 Docker、密钥或模型调用。',
          )} />
          <CodeBlock lang={lang} label={t('Shell · Local reference check', 'Shell · 本地验证参考解')} text={quickstart} />
          <Paragraph text={t(
            'For the v3 examples and candidate checks below, build the Docker grader from the repository root. Do not run untrusted answers on your host. Track A scenario checks may also require local tools: Node 24, Go 1.26 or stable Rust.',
            '下方 v3 示例和候选题验证需在仓库根目录构建 Docker 评分镜像。不可信答卷不要直接在本机运行。A 轨的场景核验还可能需要本机安装 Node 24、Go 1.26 或稳定版 Rust。',
          )} />
          <CodeBlock lang={lang} label={t('Shell · Grader image', 'Shell · 评分镜像')} text={graderImage} />
        </GuideSection>

        <GuideSection index={1} lang={lang}>
          <Paragraph text={t(
            '`slb export` strips private verifiers, reference solutions, and hidden test patches before handing a workspace to the contestant. The commands below use reference files only to smoke-test your environment.',
            '`slb export` 会在导出任务目录时剥离私有验证器、参考实现与隐藏测试补丁。下方示例使用参考实现进行本地冒烟验证，正式评测时替换为模型输出即可。',
          )} />

          <div className="space-y-3 pt-2">
            <h3 className="font-display text-base font-semibold text-foreground">{t('Track B · 0→1 Mechanism Design', 'Track B · 0→1 机制设计')}</h3>
            <Paragraph text={t(
              'Models implement a stateful mechanism behind a minimal event interface (Python, TypeScript, Go, or Rust) and are graded on black-box invariants rather than fixed internal APIs.',
              '模型仅围绕最小事件接口实现完整状态机制（支持 Python、TypeScript、Go、Rust），验证器只检查黑盒不变量而不约束内部结构。',
            )} />
            <CodeBlock lang={lang} label={t('Shell · Track B export & grade', 'Shell · Track B 导出与评分')} text={trackB} />
          </div>

          <div className="space-y-3 pt-4">
            <h3 className="font-display text-base font-semibold text-foreground">{t('Track C · 1→99 Engineering Implementation', 'Track C · 1→99 工程实现')}</h3>
            <Paragraph text={t(
              'Starts from a minimal prototype and concise `intent.md`. The same submission is graded sequentially across `functional`, `concurrent`, and `crash_recovery` (`SIGKILL`).',
              '从基础原型与简短 `intent.md` 出发，同一份提交依次通过 `functional`、`concurrent` 与 `crash_recovery`（`SIGKILL`）三档验证。',
            )} />
            <CodeBlock lang={lang} label={t('Shell · Track C all three profiles', 'Shell · Track C 三档评分')} text={trackC} />
          </div>

          <div className="space-y-3 pt-4">
            <h3 className="font-display text-base font-semibold text-foreground">{t('Track A · 99→100 Paired A1 + A2 on Real OSS', 'Track A · 99→100 真实开源仓成对 A1 + A2')}</h3>
            <Paragraph text={t(
              'The five new A1 tasks require a failing reproducer and predictions of the original behavior. A2 gives only symptoms and checks that the fix preserves other behavior. Run `verify-a-gt` only on trusted fixtures.',
              '五道新题的 A1 要求编写复现测试并预测原有行为。A2 只给故障现象，要求修好问题并保留原有功能。只对可信题包运行 `verify-a-gt`。',
            )} />
            <CodeBlock lang={lang} label={t('Shell · Track A certify & grade', 'Shell · Track A 校核与评分')} text={trackA} />
          </div>
        </GuideSection>

        <GuideSection index={2} lang={lang}>
          {selectSuite}
          <p aria-live="polite" className="text-sm font-medium tabular-nums">
            {t(`${tasks} tasks · ${answers} submissions · ${reports} component grades`,
              `${tasks} 道题 · ${answers} 份独立作答 · ${reports} 份判分报告`)}
          </p>
          <Paragraph text={t(
            'Preview with `--dry-run` without calling a model. A1 and A2 are independent; each C answer is graded three ways. To collect answers, build both images, configure the provider, replace `my-model` and remove `--dry-run`.',
            '先用 `--dry-run` 预览，不调用模型。A1、A2 独立作答，C 轨每份代码测三档。实际运行前先构建两个镜像，配置模型服务，替换 `my-model` 并移除 `--dry-run`。',
          )} />
          <CodeBlock lang={lang} label={t(`Shell · Preview ${tasks} tasks`, `Shell · 预览 ${tasks} 题评测`)} text={preview(scope)} />
          <div className="rounded-lg border border-border bg-secondary p-3 sm:px-4">
            <Paragraph text={t(
              'Only runs with separate contestant and grader containers can meet `--require-official`. The inner Codex sandbox option shown here is for the isolated contestant image only. Keep credentials out of the command line.',
              '只有作答和判分分别运行在隔离容器中，才可能通过 `--require-official`。示例的 Codex 内层沙箱参数仅适用于独立作答容器。密钥由环境变量传入。',
            )} />
          </div>
        </GuideSection>

        <GuideSection index={3} lang={lang}>
          <Paragraph text={t(
            'Build `docker/Dockerfile.multilang` (Python, Node/TS, Go, Rust) and pass `--sandbox docker --docker-image slb-multilang:2027` to grade inside a network-disabled, non-root, read-only container. Docker mode fails fast instead of falling back to host execution.',
            '构建 `docker/Dockerfile.multilang`（内置 Python、Node/TS、Go、Rust）并传入 `--sandbox docker --docker-image slb-multilang:2027`，即可在断网、非 root、只读根文件系统的容器中评分；Docker 不可用时会直接报错而不会回退本机执行。',
          )} />
          <CodeBlock lang={lang} label={t('Shell · Build grader and contestant images', 'Shell · 构建评分与作答镜像')} text={docker} />
        </GuideSection>

        <GuideSection index={4} lang={lang}>
          <h3 className="text-base font-medium">{t('Verdicts and budgets for the new tasks', '新增题的判定和时间预算')}</h3>
          <dl className="divide-y divide-border border-y border-border">
            <div className="grid gap-1 py-3 sm:grid-cols-[155px_1fr] sm:gap-4">
              <dt className="font-mono text-xs leading-6">verdict</dt>
              <dd className="text-sm leading-6 text-muted-foreground">
                <code className="text-pass">PASS</code> {t('all gates cleared ·', '全部门禁通过 ·')}{' '}
                <code className="text-fail">FAIL</code> {t('counterexample found ·', '发现反例 ·')}{' '}
                <code className="text-foreground">INVALID</code> {t('malformed submission ·', '提交格式无效 ·')}{' '}
                <code className="text-foreground">INCONCLUSIVE</code> {t('no decision, e.g. a checker timeout or infrastructure error. Missing results do not count as failures.', '无法判定，例如验证器超时或环境异常。缺项不算作答失败。')}
              </dd>
            </div>
            <div className="grid gap-1 py-3 sm:grid-cols-[155px_1fr] sm:gap-4">
              <dt className="font-mono text-xs leading-6">coverage</dt>
              <dd className="text-sm leading-6 text-muted-foreground">
                <RichText
                  text={t(
                    'Verification depth reached, such as `SAMPLED(15)` or `A2_P2P(3/3)`.',
                    '实际达到的验证深度，例如 `SAMPLED(15)`、`A2_P2P(3/3)`。',
                  )}
                />
              </dd>
            </div>
            <div className="grid gap-1 py-3 sm:grid-cols-[155px_1fr] sm:gap-4">
              <dt className="font-mono text-xs leading-6">termination_reason</dt>
              <dd className="text-sm leading-6 text-muted-foreground">
                <RichText
                  text={t(
                    'Distinguish `CANDIDATE_DEADLINE_VIOLATION` from `CHECKER_BUDGET_EXCEEDED` and `INFRA_ERROR`. Only the first describes a deadline missed by the answer.',
                    '区分答卷超时（`CANDIDATE_DEADLINE_VIOLATION`）、验证器预算耗尽（`CHECKER_BUDGET_EXCEEDED`）和环境异常（`INFRA_ERROR`）。只有第一种表示答卷未按时完成。',
                  )}
                />
              </dd>
            </div>
          </dl>

          <div className="overflow-x-auto border-y border-border">
            <table className="w-full text-left text-xs sm:text-sm">
              <caption className="sr-only">{t('Default time budgets', '默认时间预算')}</caption>
              <thead className="border-b border-border text-muted-foreground">
                <tr>
                  <th scope="col" className="py-2.5 pr-4 font-medium">{t('Stage', '阶段')}</th>
                  <th scope="col" className="px-3 py-2.5 font-medium">{t('Budget', '预算')}</th>
                  <th scope="col" className="py-2.5 pl-3 font-medium">{t('Notes', '说明')}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {budgets.map((budget) => (
                  <tr key={budget.en} className="align-top">
                    <th scope="row" className="py-2.5 pr-4 font-medium">{budget[lang]}</th>
                    <td className="px-3 py-2.5 font-mono tabular-nums">{budget.seconds}</td>
                    <td className="py-2.5 pl-3 leading-relaxed text-muted-foreground">
                      <RichText text={t(budget.scope, budget.scopeZh)} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <h3 className="pt-3 text-base font-medium">{t('Summarize a completed run', '汇总已完成的评测')}</h3>
          {selectSuite}
          <Paragraph text={t(
            'Pass `--require-content-digest --track-a-joint --track-c-joint` to enforce SHA-256 digest binding, paired `A1 ∧ A2` scoring, and 3-profile Track C joint scoring while outputting Full Snapshot and Post-Cutoff views.',
            '使用 `--require-content-digest --track-a-joint --track-c-joint` 校验任务内容摘要，按 `A1 ∧ A2` 与 Track C 三档全过规则计分，并同时输出全量与截止日后视图。',
          )} />
          <CodeBlock lang={lang} label={t(`Shell · Summarize ${tasks} tasks`, `Shell · 汇总 ${tasks} 题`)} text={summarize(scope)} />

          <dl className="grid gap-3 sm:grid-cols-2">
            <div className="rounded-lg border border-border bg-card p-4">
              <dt className="mb-1 font-mono text-sm font-semibold">{t('Full Snapshot', 'Full Snapshot（全量快照）')}</dt>
              <dd className="text-sm leading-6 text-muted-foreground">
                <RichText
                  text={t(
                    'The full `v2027.03.0.public.json` contains 90 tasks and 119 entries. By default, only the 48 active tasks are scored. The delta snapshot covers the 12 new tasks.',
                    '完整快照 `v2027.03.0.public.json` 含 90 题、119 个评测项，默认只计 48 道主榜题。增量快照仅含 12 道新题。',
                  )}
                />
              </dd>
            </div>
            <div className="rounded-lg border border-border bg-card p-4">
              <dt className="mb-1 font-mono text-sm font-semibold">{t('Post-Cutoff', 'Post-Cutoff（截止日后）')}</dt>
              <dd className="text-sm leading-6 text-muted-foreground">
                <RichText
                  text={t(
                    'Filters strictly to tasks whose `origin_date` is later than `--knowledge-cutoff` (e.g. `2026-10-01`) to measure generalization on fresh tasks.',
                    '仅纳入 `origin_date` 严格晚于 `--knowledge-cutoff`（如 `2026-10-01`）的任务，衡量模型在新题上的泛化能力。',
                  )}
                />
              </dd>
            </div>
          </dl>
        </GuideSection>
        <GuideSection index={5} lang={lang}>
          <CandidatePanel lang={lang} />
        </GuideSection>
      </article>
    </div>
  )
}
