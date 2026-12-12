import { ArrowUpRight, Check, Copy, Terminal, X } from 'lucide-react'
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { COPY, QUADRANT_LABELS, STATUS_LABELS, TRACK_META } from '../data/i18n'
import type { Lang, TaskItem, TrackId } from '../types'
import { RichText } from './RichText'

interface TaskDrawerProps {
  task: TaskItem | null
  snapshot: string
  onClose: () => void
  lang: Lang
}

const pillClass = 'inline-flex items-center gap-1.5 rounded-full border border-border bg-secondary/70 px-2.5 py-0.5 font-mono tabular-nums text-[11px]'
const buttonClass = 'inline-flex shrink-0 cursor-pointer items-center justify-center gap-1.5 rounded-md border border-border px-2.5 py-1.5 font-mono tabular-nums text-[11px] text-muted-foreground transition-colors hover:border-foreground/25 hover:bg-secondary hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-foreground'

async function copyText(text: string, button: HTMLButtonElement) {
  try {
    await navigator.clipboard.writeText(text)
    return
  } catch {
    const input = document.createElement('textarea')
    input.value = text
    input.readOnly = true
    input.className = 'fixed top-0 left-0 opacity-0 pointer-events-none'
    const container = button.closest('dialog') ?? document.body
    container.appendChild(input)
    input.select()
    try {
      if (!document.execCommand('copy')) throw new Error('Clipboard unavailable')
    } finally {
      input.remove()
      button.focus({ preventScroll: true })
    }
  }
}

export function CopyButton({ text, lang }: { text: string; lang: Lang }) {
  const [feedback, setFeedback] = useState<{ text: string; result: 'copied' | 'failed' } | null>(null)
  const timer = useRef<number | undefined>(undefined)
  useEffect(() => () => window.clearTimeout(timer.current), [])

  const state = feedback?.text === text ? feedback.result : null
  const labels = COPY[lang].cta
  const label = state === 'copied' ? labels.copied : state === 'failed'
    ? (lang === 'zh' ? '复制失败' : 'Copy failed') : labels.copyCmd

  return (
    <button
      type="button"
      className={buttonClass}
      onClick={async (event) => {
        const button = event.currentTarget
        let result: 'copied' | 'failed' = 'copied'
        try {
          await copyText(text, button)
        } catch {
          result = 'failed'
        }
        if (!button.isConnected) return
        window.clearTimeout(timer.current)
        setFeedback({ text, result })
        timer.current = window.setTimeout(() => setFeedback(null), 1800)
      }}
    >
      {state === 'copied' ? <Check className="size-3" aria-hidden="true" /> : <Copy className="size-3" aria-hidden="true" />}
      <span aria-live="polite">{label}</span>
    </button>
  )
}

const verifiers: Record<TrackId, { en: string[]; zh: string[] }> = {
  B: {
    en: [
      'Gate 1 · Safety invariants across event-driven callbacks',
      'Gate 2 · Non-trivial liveness and workflow progress',
      'Gate 3 · Bounded cleanup and recovery after crashes or timeouts',
      'Gate 4 · Seeded event interleavings and checks against independent reference designs',
    ],
    zh: [
      '门禁 1 · 外部事件回调下的安全性不变量检验',
      '门禁 2 · 活性与有效进展检验（排除一刀切拒服）',
      '门禁 3 · 崩溃、断连与超时下的有界清理和恢复',
      '门禁 4 · 按固定种子打乱事件次序，以不同架构的参考实现校验规则',
    ],
  },
  C: {
    en: [
      'Functional · End-to-end behavior derived from the starter prototype and intent.md',
      'Concurrent · Check conflicting operations and progress of independent work',
      'Crash Recovery · Verify committed state and external effects after restart',
    ],
    zh: [
      'Functional · 基于初始原型与 intent.md 验收端到端基础行为',
      'Concurrent · 检查操作冲突和独立任务能否继续执行',
      'Crash Recovery · 检查进程重启后的数据恢复和外部操作是否重复',
    ],
  },
  A2: {
    en: [
      'Stage 1 (A1) · Explicit runtime state-machine reconstruction + execution-verified predictions',
      'Stage 2 (A2) · Symptom-based patch verified against upstream F2P and P2P suites',
      'Joint Gate · Path-scope guard + mandatory A1 ∧ A2 joint pass',
    ],
    zh: [
      '第一阶段（A1）· 从源码还原运行态状态机并验证现状场景预测',
      '第二阶段（A2）· 仅依据故障症状修复开源仓库并通过 F2P / P2P 测试',
      '联合门禁 · 路径修改约束检查与强制 A1 ∧ A2 联合通过',
    ],
  },
}

function getCommands(task: TaskItem, lang: Lang) {
  const { task_id: id, track } = task
  const path = task.task_dir
  const en = lang === 'en'

  if (track === 'A2') {
    return [
      {
        label: en ? 'Export leak-free A1 & A2 packages' : '导出无泄露 A1 与 A2 任务包',
        text: `uv run slb export --task ${path} --track A1 --out ../bench-eval-vault/exports/${id}_a1\nuv run slb export --task ${path} --track A2 --out ../bench-eval-vault/exports/${id}_a2`,
      },
      {
        label: en ? 'Self-certify paired A1 + A2 ground truth' : '自证 A1 + A2 双阶段真值',
        text: `uv run slb verify-a-gt --task ${path} --sandbox docker`,
      },
      {
        label: en ? 'Grade the A1 diagnosis' : '评测 A1 诊断',
        text: `uv run slb grade --task ${path} --track A1 --candidate ./a1_submission.json${task.a1_mode === 'exec_repro' ? ' --sandbox docker' : ''}`,
      },
      {
        label: en ? 'Grade A2 patch inside Docker sandbox' : '在 Docker 隔离沙箱内评阅 A2 补丁',
        text: `uv run slb grade --task ${path} --track A2 \\\n  --candidate ./submission.patch --sandbox docker --docker-image slb-multilang:2027`,
      },
    ]
  }

  if (track === 'C') {
    return [
      {
        label: en ? 'Export rough prototype + intent.md' : '导出粗糙原型与 intent.md',
        text: `uv run slb export --task ${path} --track C --out ../bench-eval-vault/exports/${id}`,
      },
      {
        label: en ? 'Grade across all 3 real-world profiles' : '用同一份代码完成三档评测',
        text: `for profile in functional concurrent crash_recovery; do\n  uv run slb grade --task ${path} --track C --profile "$profile" --candidate ${task.verification_mode === 'v2_http_sqlite' ? './server.py' : './workspace'} --sandbox docker\ndone`,
      },
    ]
  }

  const extension = { python: 'py', typescript: 'ts', go: 'go', rust: 'rs' }[task.language ?? 'python']
  return [
    {
      label: en ? 'Export open mechanism brief + world harness' : '导出 0→1 开放设计题面与世界协议',
      text: `uv run slb export --task ${path} --track B --out ../bench-eval-vault/exports/${id}`,
    },
    {
      label: en ? 'Grade a candidate mechanism module' : '黑盒评测候选机制实现',
      text: `uv run slb grade --task ${path} --track B --candidate ./solution.${extension} --sandbox docker`,
    },
  ]
}

function OpenTaskDrawer({ task, snapshot, onClose, lang }: Omit<TaskDrawerProps, 'task'> & { task: TaskItem }) {
  const dialogRef = useRef<HTMLDialogElement>(null)
  const titleId = useId()
  const summaryId = useId()
  const en = lang === 'en'
  const track = TRACK_META[task.track]
  const gates = [...verifiers[task.track][lang]]
  if (task.a1_mode === 'exec_repro') {
    gates[0] = en
      ? 'A1 · Predict scenario outcomes and write a test that fails on the base and neutral trees and passes after repair'
      : 'A1 · 预测场景结果，并编写复现测试。原版和仅改注释的版本须失败，修复后须通过'
  }

  useLayoutEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return
    const opener = document.activeElement
    const overflow = document.body.style.overflow
    dialog.showModal()
    document.body.style.overflow = 'hidden'
    return () => {
      dialog.close()
      document.body.style.overflow = overflow
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true })
    }
  }, [])

  const metadata = [
    { label: en ? 'Language' : '编程语言', value: task.language, mono: true },
    { label: en ? 'Evaluation' : '评测方式', value: task.a1_mode
      ? (task.a1_mode === 'exec_repro' ? (en ? 'Reproducer + patch' : '可执行复现与修复') : (en ? 'State model + patch' : '状态建模与修复'))
      : (task.track === 'C' ? (en ? 'Three profiles' : '三档联合') : (en ? 'Four gates' : '四项检查')), mono: false },
    { label: en ? 'Domain Quadrant' : '领域象限', value: QUADRANT_LABELS[task.quadrant][lang] },
    { label: en ? 'Task Format' : '任务形态', value: task.verification_mode, mono: true },
    { label: en ? 'Origin Date' : '原始日期', value: <time dateTime={task.origin_date}>{task.origin_date}</time>, mono: true },
    { label: en ? 'Test Suite' : '验证测试', value: task.test_file, mono: true },
  ]

  return (
    <dialog
      ref={dialogRef}
      lang={en ? 'en' : 'zh-CN'}
      aria-labelledby={titleId}
      aria-describedby={summaryId}
      className="fixed inset-0 m-0 h-dvh max-h-none w-full max-w-none overflow-hidden bg-transparent p-0 font-sans text-foreground backdrop:bg-black/35 backdrop:backdrop-blur-[1px] open:flex open:justify-end"
      onCancel={(event) => { event.preventDefault(); onClose() }}
      onClick={(event) => { if (event.target === event.currentTarget) onClose() }}
    >
      <div className="h-full w-full max-w-xl overflow-y-auto overscroll-contain border-l border-border bg-background shadow-2xl transition-transform duration-200 ease-out starting:translate-x-full motion-reduce:transition-none">
        <div className="px-5 py-6 sm:px-8 sm:py-8">
          <header>
            <div className="flex items-start justify-between gap-3">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className={pillClass}>
                  <span className="size-2 shrink-0 rounded-full" style={{ backgroundColor: track.cssVar }} aria-hidden="true" />
                  {track.code} <span className="text-muted-foreground">· {track.stage}</span>
                </span>
                <span className={pillClass}>
                  {task.wave === 0 ? (en ? 'Flagship' : '旗舰样板') : (en ? `Wave ${task.wave}` : `第 ${task.wave} 批`)}
                </span>
                <span className={pillClass}>{STATUS_LABELS[task.status][lang]}</span>
                <span className={pillClass}>{task.retired_reason ? (en ? 'Archived' : '已归档') : (en ? 'Active' : '主榜')}</span>
              </div>
              <button
                type="button"
                aria-label={en ? 'Close task details' : '关闭任务详情'}
                onClick={onClose}
                className="grid size-8 shrink-0 cursor-pointer place-items-center rounded-md border border-border text-muted-foreground transition-colors hover:border-foreground/25 hover:bg-secondary hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-foreground"
              >
                <X className="size-4" aria-hidden="true" />
              </button>
            </div>
            <h2 id={titleId} className="mt-5 text-2xl leading-tight font-semibold tracking-tight sm:text-3xl">
              {en ? task.title : (task.title_zh ?? task.title)}
            </h2>
            <div className="mt-2 flex flex-wrap items-center gap-x-2.5 gap-y-1">
              <code className="min-w-0 [overflow-wrap:anywhere] font-mono text-xs tabular-nums text-muted-foreground">{task.task_id}</code>
              <CopyButton text={task.task_id} lang={lang} />
            </div>
            <p id={summaryId} className="mt-4 text-sm leading-relaxed text-muted-foreground">
              {en ? task.summary : (task.summary_zh ?? task.summary)}
            </p>
          </header>

          <div className="mt-6 border-t border-border pt-5">
            <dl className="grid grid-cols-2 gap-x-4 gap-y-4">
              {metadata.map(({ label, value, mono }) => (
                <div key={label} className="min-w-0">
                  <dt className="text-[11px] font-medium text-muted-foreground">{label}</dt>
                  <dd className={`mt-1 [overflow-wrap:anywhere] text-xs leading-relaxed ${mono ? 'font-mono tabular-nums' : ''}`}>{value}</dd>
                </div>
              ))}
            </dl>
            <dl className="mt-4 grid grid-cols-2 gap-x-4 border-t border-border/70 pt-4">
              <div className="min-w-0">
                <dt className="text-[11px] font-medium text-muted-foreground">
                  {task.upstream_repo ? (en ? 'Upstream OSS Repo' : '上游开源仓库') : (en ? 'Snapshot' : '所属快照')}
                </dt>
                <dd className="mt-1 [overflow-wrap:anywhere] font-mono text-xs tabular-nums">
                  {task.upstream_repo
                    ? `${task.upstream_repo}${task.license ? ` (${task.license})` : ''}`
                    : snapshot}
                </dd>
              </div>
              {task.pr_url && (
                <div>
                  <dt className="text-[11px] font-medium text-muted-foreground">GitHub</dt>
                  <dd className="mt-1">
                    <a href={task.pr_url} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 font-mono text-xs tabular-nums underline decoration-border underline-offset-4 hover:decoration-foreground">
                      {task.pr_url.includes('/commit/') ? (en ? 'Upstream commit' : '上游提交')
                        : task.pr_number === null ? (en ? 'Task source' : '题目源码') : `PR #${task.pr_number}`}
                      <ArrowUpRight className="size-3" aria-hidden="true" />
                    </a>
                  </dd>
                </div>
              )}
            </dl>
          </div>

          <section className="mt-7 border-t border-border pt-5">
            <h3 className="text-sm font-semibold">{en ? 'Verification Gates' : '黑盒自动验证关卡'}</h3>
            <ul className="mt-3 divide-y divide-border/70">
              {gates.map((gate, index) => (
                <li key={gate} className="flex items-baseline gap-3 py-2.5 text-[13px] leading-relaxed">
                  <span className="font-mono text-[11px] tabular-nums text-muted-foreground" aria-hidden="true">{String(index + 1).padStart(2, '0')}</span>
                  <span>{gate}</span>
                </li>
              ))}
            </ul>
          </section>

          <section className="mt-7">
            <h3 className="flex items-center gap-2 text-sm font-semibold"><Terminal className="size-4 text-muted-foreground" aria-hidden="true" /> {en ? 'Run locally' : '本地命令'}</h3>
            <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
              <RichText
                text={en ? 'From the repository root, run `uv sync` and build `slb-multilang:2027` first.' : '在仓库根目录先执行 `uv sync` 并构建 `slb-multilang:2027` 评分镜像。'}
              />
            </p>
            <div className="mt-3 space-y-2.5">
              {getCommands(task, lang).map(({ label, text }) => (
                <div key={label} className="overflow-hidden rounded-xl border border-border bg-secondary/70">
                  <div className="flex items-center justify-between gap-3 border-b border-border px-3 py-2">
                    <span className="text-xs font-medium text-muted-foreground">{label}</span>
                    <CopyButton text={text} lang={lang} />
                  </div>
                  <pre className="overflow-x-auto p-3 font-mono text-xs leading-relaxed tabular-nums"><code>{text}</code></pre>
                </div>
              ))}
            </div>
          </section>
        </div>
      </div>
    </dialog>
  )
}

export function TaskDrawer({ task, ...props }: TaskDrawerProps) {
  return task ? <OpenTaskDrawer key={task.task_id} task={task} {...props} /> : null
}
