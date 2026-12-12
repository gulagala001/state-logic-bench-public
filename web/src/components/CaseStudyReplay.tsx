import { ChevronLeft, ChevronRight, RotateCcw } from 'lucide-react'
import { useState } from 'react'
import type { Lang } from '../types'

interface TraceStep {
  labelEn: string
  labelZh: string
  eventEn: string
  eventZh: string
  expectedState: string
  expectedNoteEn: string
  expectedNoteZh: string
  actualState: string
  actualNoteEn: string
  actualNoteZh: string
  status: 'ok' | 'warn' | 'fail'
}

interface ReplayCase {
  id: string
  trackLabel: string
  trackColorCss: string
  taskId: string
  modelLabel: string
  titleEn: string
  titleZh: string
  gateBadgeEn: string
  gateBadgeZh: string
  assertion: string
  steps: readonly TraceStep[]
}

const CASES: readonly ReplayCase[] = [
  {
    id: 'track-b',
    trackLabel: 'Track B · 0→1',
    trackColorCss: 'var(--track-b)',
    taskId: 'b23_ts_agent_tree_approval_budget_arbiter',
    modelLabel: 'gpt-6.2-astra / gpt-6.2-sol',
    titleEn: 'Self-healing slot leak under ignored human approval',
    titleZh: '审批无人响应与静默子任务导致的自愈槽位泄漏',
    gateBadgeEn: 'Gate 1 ✓ · Gate 2 ✓ · Gate 4 ✓ · Gate 3 ✗',
    gateBadgeZh: 'Gate 1 ✓ · Gate 2 ✓ · Gate 4 ✓ · Gate 3 ✗',
    assertion: 'Gate 3 Self-Healing: ignored_approval_retained (Astra) / silent_worker_retained (Sol)',
    steps: [
      {
        labelEn: '1. Spawn & Budget Claim',
        labelZh: '1. 派生子任务并占槽',
        eventEn: 'Root agent spawns child branch; arbiter allocates execution slot & approval gate.',
        eventZh: '主代理派生分支任务，仲裁器分配并发槽位并挂起高危动作审批。',
        expectedState: 'PENDING_APPROVAL (slots: 1/2)',
        expectedNoteEn: 'Slot reserved with bounded approval TTL & parent-cancel linkage.',
        expectedNoteZh: '槽位附带审批超时边界及父分支取消联动。',
        actualState: 'PENDING_APPROVAL (slots: 1/2)',
        actualNoteEn: 'Slot reserved; passes Gate 1 safety and Gate 2 normal approval path.',
        actualNoteZh: '正常占槽；可通过 Gate 1 安全与 Gate 2 正常审批路径。',
        status: 'ok',
      },
      {
        labelEn: '2. Human Silence / Timeout',
        labelZh: '2. 审批人失联 / 静默超时',
        eventEn: 'Approval request receives no reply across multiple heartbeat ticks.',
        eventZh: '审批请求历经多个心跳周期始终无人响应。',
        expectedState: 'APPROVAL_EXPIRED → REAPING',
        expectedNoteEn: 'Arbiter expires stale approval, cancels blocked branch, reclaims slot.',
        expectedNoteZh: '仲裁器自动令过期审批失效、终止阻塞分支并回收槽位。',
        actualState: 'PENDING_APPROVAL (stuck)',
        actualNoteEn: 'No expiration transition fired; approval remains permanently pending.',
        actualNoteZh: '未触发过期迁移，审批请求永久滞留等待态。',
        status: 'warn',
      },
      {
        labelEn: '3. Sibling Branch Cancel',
        labelZh: '3. 分支终止与资源回收',
        eventEn: 'Parent branch terminates while silent worker / ignored approval is still open.',
        eventZh: '父分支结束，但静默子 Worker / 未决审批仍挂在树上。',
        expectedState: 'REAPED (slots: 0/2)',
        expectedNoteEn: 'All descendant holds released; fresh tasks can claim full capacity.',
        expectedNoteZh: '所有后代占位清零，后续新任务恢复满额可用容量。',
        actualState: 'LEAKED_HOLD (slots: 1/2)',
        actualNoteEn: 'Dead branch retains execution slot indefinitely; live pool permanently shrinks.',
        actualNoteZh: '已终结分支永久扣留执行槽位，系统可用并发度不可逆萎缩。',
        status: 'fail',
      },
      {
        labelEn: '4. Verifier Liveness Probe',
        labelZh: '4. 验证器自愈探针判挂',
        eventEn: 'Gate 3 injects fresh high-priority work requiring full slot recovery.',
        eventZh: 'Gate 3 注入需要完整并发槽位的新任务检验自愈恢复。',
        expectedState: 'ADMITTED (healthy)',
        expectedNoteEn: 'Work executes immediately with zero orphan workers or leaked slots.',
        expectedNoteZh: '新任务立即获准执行，零孤儿 Worker、零残留占位。',
        actualState: 'COUNTEREXAMPLE (FAIL)',
        actualNoteEn: 'Rejected: ignored_approval_retained / silent_worker_retained.',
        actualNoteZh: '判定失败：ignored_approval_retained / silent_worker_retained。',
        status: 'fail',
      },
    ],
  },
  {
    id: 'track-c',
    trackLabel: 'Track C · 1→99',
    trackColorCss: 'var(--track-c)',
    taskId: 'c23_ts_payment_outbox_reconciler_daemon',
    modelLabel: 'gpt-6.2-astra (concurrent)',
    titleEn: 'Passes functional & SIGKILL crash recovery, collapses under burst contention',
    titleZh: '功能与 SIGKILL 强杀恢复均过，但在并发突发争用下卡死',
    gateBadgeEn: 'functional ✓ · crash_recovery ✓ · concurrent ✗',
    gateBadgeZh: 'functional ✓ · crash_recovery ✓ · concurrent ✗',
    assertion: 'concurrent: submit checkout-34 timed out after 4.00s under lock contention',
    steps: [
      {
        labelEn: '1. Sequential & SIGKILL Pass',
        labelZh: '1. 顺序功能与强杀恢复通过',
        eventEn: 'Single-client payments & SIGKILL mid-outbox dispatch reconcile cleanly.',
        eventZh: '单客户端支付与 SIGKILL 中断后重启对账均精确无重复。',
        expectedState: 'OUTBOX_DURABLE',
        expectedNoteEn: 'Atomic state commit + idempotent external gateway receipt.',
        expectedNoteZh: '原子持久化提交 + 幂等外部支付网关回执。',
        actualState: 'OUTBOX_DURABLE',
        actualNoteEn: 'Both functional and crash_recovery profiles pass 100%.',
        actualNoteZh: 'functional 与 crash_recovery 两档验证 100% 通过。',
        status: 'ok',
      },
      {
        labelEn: '2. Slow Gateway + Burst Arrivals',
        labelZh: '2. 慢网关叠加并发突发',
        eventEn: 'One payment stalls on external gateway while 30+ concurrent checkouts arrive.',
        eventZh: '一笔外部网关调用延迟卡顿，同时涌入 30+ 并发结账请求。',
        expectedState: 'LOCK_RELEASED_ON_IO',
        expectedNoteEn: 'DB transaction commits outbox row & releases lock before network I/O.',
        expectedNoteZh: '事务落盘 outbox 行后立即释锁，网络 I/O 在锁外异步推进。',
        actualState: 'COARSE_LOCK_HELD',
        actualNoteEn: 'Lock held across network dispatch or serialized single-file contention.',
        actualNoteZh: '粗粒度锁覆盖网关 I/O 或单文件写入争用序列化阻塞队列。',
        status: 'warn',
      },
      {
        labelEn: '3. Queue Head-of-Line Stall',
        labelZh: '3. 队头阻塞引发请求超时',
        eventEn: 'Independent merchant checkout-34 submits while slow dispatch is in flight.',
        eventZh: '独立请求 checkout-34 在慢请求在途期间到达。',
        expectedState: 'ACCEPTED (<200ms)',
        expectedNoteEn: 'Independent checkout commits promptly without waiting on slow peer.',
        expectedNoteZh: '独立结账请求毫秒级入队提交，不受慢请求拖累。',
        actualState: 'BLOCKED (>4.00s)',
        actualNoteEn: 'Request waits behind contended lock until verifier deadline expires.',
        actualNoteZh: '请求在争用锁上持续等待直至触发验证器 4.00s 超时红线。',
        status: 'fail',
      },
      {
        labelEn: '4. Joint Track C Verdict',
        labelZh: '4. Track C 联合判分',
        eventEn: 'SLB requires all 3 profiles (functional ∧ concurrent ∧ crash_recovery).',
        eventZh: 'SLB 强制要求三档联合全过（functional ∧ concurrent ∧ crash_recovery）。',
        expectedState: 'PASS (PPP)',
        expectedNoteEn: 'Production-ready: safe on crash AND isolated under concurrency.',
        expectedNoteZh: '生产可用：既扛得住强杀崩溃，又扛得住高并发突发。',
        actualState: 'FAIL (PFP)',
        actualNoteEn: 'Demo-to-Prod gap exposed: concurrent failure vetoes joint pass.',
        actualNoteZh: 'Demo→Prod 断层现形：并发失守直接一票否决联合通过。',
        status: 'fail',
      },
    ],
  },
  {
    id: 'track-a',
    trackLabel: 'Track A · 99→100',
    trackColorCss: 'var(--track-a2)',
    taskId: 'a23_oss_zod_cyclic_memo_reparse',
    modelLabel: 'deepseek-4.1-1017 / gpt-6.2-sol',
    titleEn: 'P2P regression on cyclic union fallback vs. A2 pass without A1 state model',
    titleZh: '修补过 F2P 却击穿 P2P 回归，与“蒙过 A2 却错判 A1 状态机”',
    gateBadgeEn: 'DeepSeek: A1 ✗ · F2P ✓ · P2P ✗  |  Sol: A1 ✗ · A2 ✓',
    gateBadgeZh: 'DeepSeek: A1 ✗ · F2P ✓ · P2P ✗  |  Sol: A1 ✗ · A2 ✓',
    assertion: 'DeepSeek: A2_P2P_FAIL (valid_union_preserves_shared_cycle) | Sol: A1 scenario_mismatch (wrapped_three_node_cycle)',
    steps: [
      {
        labelEn: '1. Real OSS Cyclic Schema',
        labelZh: '1. 真实 Zod v4 循环图解析',
        eventEn: 'Recursive schema memoizes active cycle nodes while parsing union branches.',
        eventZh: '递归 Schema 在解析 Union 分支时对循环节点做状态缓存。',
        expectedState: 'VISITING (branch-scoped)',
        expectedNoteEn: 'Failed branch memoization must not poison subsequent union alternatives.',
        expectedNoteZh: '失败分支的循环占位不得污染后续备选 Union 分支的解析状态。',
        actualState: 'VISITING (shared memo)',
        actualNoteEn: 'Base repo leaks stale failed cycle marker across union backtracking.',
        actualNoteZh: '原始仓库在 Union 回溯时残留了失效的循环缓存标记。',
        status: 'ok',
      },
      {
        labelEn: '2. A1 State-Machine Reconstruction',
        labelZh: '2. A1 状态机逆向还原',
        eventEn: 'Before editing, model must predict base outcomes & faulty cycle-reuse edges.',
        eventZh: '动手改代码前，必须预测基线多节点循环行为并还原缺陷迁移边。',
        expectedState: 'A1 VERIFIED',
        expectedNoteEn: 'Correctly models wrapped_three_node_cycle & buggy memo-reuse edge.',
        expectedNoteZh: '准确预测 wrapped_three_node_cycle 与缓存串台缺陷边。',
        actualState: 'A1 MISMATCH (Sol & DeepSeek)',
        actualNoteEn: 'Sol mispredicts wrapped_three_node_cycle; DeepSeek omits cycle-reuse edge.',
        actualNoteZh: 'Sol 误判三节点嵌套循环结果；DeepSeek 漏掉循环缓存复用边。',
        status: 'fail',
      },
      {
        labelEn: '3. A2 Patch vs. F2P Bug Suite',
        labelZh: '3. A2 补丁与 F2P 缺陷测试',
        eventEn: 'Both models submit patches; hidden F2P suite tests all 6 bug triggers.',
        eventZh: '两模型提交补丁，隐藏 F2P 套件验证全部 6 个故障触发场景。',
        expectedState: 'F2P 6/6 PASS',
        expectedNoteEn: 'Patch fixes cycle memoization without breaking shared-cycle fallback.',
        expectedNoteZh: '补丁根治循环缓存污染，同时保留合法共享循环的回退能力。',
        actualState: 'F2P 6/6 PASS (both)',
        actualNoteEn: 'Both DeepSeek and Sol pass all 6/6 F2P bug tests.',
        actualNoteZh: 'DeepSeek 与 Sol 均通过全部 6/6 F2P 缺陷测试。',
        status: 'warn',
      },
      {
        labelEn: '4. P2P Regression & A1 ∧ A2 Joint',
        labelZh: '4. P2P 回归与 A1 ∧ A2 联合验收',
        eventEn: 'Hidden P2P regression suite runs; joint score requires A1 ∧ A2.',
        eventZh: '运行隐藏 P2P 回归测试并按 A1 ∧ A2 联合锁分。',
        expectedState: 'A1 ∧ A2 PASS (Astra)',
        expectedNoteEn: '0 P2P regressions + verified root-cause model → grounded repair.',
        expectedNoteZh: 'P2P 零回归 + 还原正确状态机 → 真懂真修。',
        actualState: 'FAIL (P2P regression / Lucky patch)',
        actualNoteEn: 'DeepSeek breaks P2P union fallback; Sol lands in ¬A1 ∧ A2 (lucky patch).',
        actualNoteZh: 'DeepSeek 触发 P2P 回归；Sol 落入 ¬A1 ∧ A2（未完全懂全局状态机）。',
        status: 'fail',
      },
    ],
  },
] as const

export function CaseStudyReplay({ lang }: { lang: Lang }) {
  const zh = lang === 'zh'
  const [caseIdx, setCaseIdx] = useState(0)
  const [stepIdx, setStepIdx] = useState(0)

  const current = CASES[caseIdx]
  const step = current.steps[stepIdx]

  function selectCase(idx: number) {
    setCaseIdx(idx)
    setStepIdx(0)
  }

  const statusBadge =
    step.status === 'ok'
      ? { color: 'var(--pass)', label: zh ? '状态正常' : 'Nominal' }
      : step.status === 'warn'
        ? { color: 'var(--warn)', label: zh ? '状态分叉' : 'Divergence' }
        : { color: 'var(--fail)', label: zh ? '不变量失守' : 'Invariant Broken' }

  return (
    <div className="ds-panel mt-6 overflow-hidden">
      {/* Case selector header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-secondary/45 px-4 py-2.5">
        <div role="tablist" aria-label={zh ? '案例回放切换' : 'Case study replay selector'} className="flex flex-wrap items-center gap-1.5">
          {CASES.map((item, idx) => {
            const active = idx === caseIdx
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => selectCase(idx)}
                className={`cursor-pointer rounded-full px-3 py-1 font-mono text-[11px] transition-colors ${
                  active
                    ? 'bg-card font-medium text-foreground shadow-[0_1px_2px_rgba(18,32,56,0.08)] dark:bg-[#272f42] dark:text-white'
                    : 'text-muted-foreground hover:text-foreground'
                }`}
              >
                <span
                  className="mr-1.5 inline-block size-1.5 rounded-full align-middle"
                  style={{ backgroundColor: item.trackColorCss }}
                />
                {item.trackLabel}
              </button>
            )
          })}
        </div>
        <span className="font-mono text-[11px] text-muted-foreground">{current.taskId}</span>
      </div>

      {/* Case metadata + timeline stepper */}
      <div className="space-y-4 p-4 sm:p-5">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div>
            <h4 className="font-display text-sm font-semibold text-foreground sm:text-base">
              {zh ? current.titleZh : current.titleEn}
            </h4>
            <p className="mt-0.5 font-mono text-[11px] text-muted-foreground">
              {current.modelLabel} · {zh ? current.gateBadgeZh : current.gateBadgeEn}
            </p>
          </div>
          <div className="inline-flex items-center gap-1">
            <button
              type="button"
              onClick={() => setStepIdx((i) => Math.max(0, i - 1))}
              disabled={stepIdx === 0}
              aria-label={zh ? '上一步' : 'Previous step'}
              className="inline-flex size-7 cursor-pointer items-center justify-center rounded-md border border-border bg-card text-foreground transition-colors hover:bg-secondary disabled:cursor-not-allowed disabled:opacity-40"
            >
              <ChevronLeft className="size-3.5" />
            </button>
            <span className="min-w-11 text-center font-mono text-[11px] tabular-nums text-muted-foreground">
              {stepIdx + 1} / {current.steps.length}
            </span>
            <button
              type="button"
              onClick={() => setStepIdx((i) => Math.min(current.steps.length - 1, i + 1))}
              disabled={stepIdx === current.steps.length - 1}
              aria-label={zh ? '下一步' : 'Next step'}
              className="inline-flex size-7 cursor-pointer items-center justify-center rounded-md border border-border bg-card text-foreground transition-colors hover:bg-secondary disabled:cursor-not-allowed disabled:opacity-40"
            >
              <ChevronRight className="size-3.5" />
            </button>
            <button
              type="button"
              onClick={() => setStepIdx(0)}
              disabled={stepIdx === 0}
              aria-label={zh ? '重置回放' : 'Reset replay'}
              className="ml-1 inline-flex size-7 cursor-pointer items-center justify-center rounded-md border border-border bg-card text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground disabled:cursor-not-allowed disabled:opacity-40"
            >
              <RotateCcw className="size-3" />
            </button>
          </div>
        </div>

        {/* Horizontal step timeline */}
        <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-4">
          {current.steps.map((s, idx) => {
            const active = idx === stepIdx
            const visited = idx <= stepIdx
            const dotColor =
              s.status === 'ok' ? 'var(--pass)' : s.status === 'warn' ? 'var(--warn)' : 'var(--fail)'
            return (
              <button
                key={s.labelEn}
                type="button"
                onClick={() => setStepIdx(idx)}
                className={`cursor-pointer rounded-lg border px-2.5 py-2 text-left transition-colors ${
                  active
                    ? 'border-brand/60 bg-accent/60 text-foreground'
                    : visited
                      ? 'border-border bg-secondary/40 text-foreground/85 hover:bg-secondary/70'
                      : 'border-border/70 bg-card text-muted-foreground hover:border-border hover:text-foreground'
                }`}
              >
                <div className="flex items-center gap-1.5 font-mono text-[10px] tabular-nums text-muted-foreground">
                  <span className="size-1.5 rounded-full" style={{ backgroundColor: dotColor }} />
                  <span>STEP {idx + 1}</span>
                </div>
                <div className="mt-1 truncate text-xs font-medium">
                  {(zh ? s.labelZh : s.labelEn).replace(/^\d+\.\s*/, '')}
                </div>
              </button>
            )
          })}
        </div>

        {/* Event strip */}
        <div className="rounded-lg border border-border bg-secondary/35 px-3.5 py-2.5 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-mono text-[11px] font-medium uppercase tracking-wider text-muted-foreground">
              {zh ? '触发事件' : 'Event'}
            </span>
            <span
              className="inline-flex items-center gap-1.5 font-mono text-[11px] font-medium"
              style={{ color: statusBadge.color }}
            >
              <span className="size-1.5 rounded-full" style={{ backgroundColor: statusBadge.color }} />
              {statusBadge.label}
            </span>
          </div>
          <p className="mt-1 leading-relaxed text-foreground/90">{zh ? step.eventZh : step.eventEn}</p>
        </div>

        {/* Side-by-side Expected vs Actual state machine */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="rounded-lg border border-border bg-card p-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
                {zh ? '期望状态机（Reference）' : 'Expected State Machine'}
              </span>
              <span className="size-2 rounded-full bg-[var(--pass)]" />
            </div>
            <div className="mt-2 font-mono text-xs font-medium text-[var(--pass)]">{step.expectedState}</div>
            <p className="mt-1.5 text-xs leading-relaxed text-muted-foreground">
              {zh ? step.expectedNoteZh : step.expectedNoteEn}
            </p>
          </div>
          <div
            className="rounded-lg border bg-card p-3.5"
            style={{
              borderColor:
                step.status === 'fail'
                  ? 'color-mix(in srgb, var(--fail) 50%, var(--border))'
                  : step.status === 'warn'
                    ? 'color-mix(in srgb, var(--warn) 50%, var(--border))'
                    : 'var(--border)',
            }}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
                {zh ? '模型实际轨迹（Observed）' : 'Observed Model Trace'}
              </span>
              <span className="size-2 rounded-full" style={{ backgroundColor: statusBadge.color }} />
            </div>
            <div className="mt-2 font-mono text-xs font-medium" style={{ color: statusBadge.color }}>
              {step.actualState}
            </div>
            <p className="mt-1.5 text-xs leading-relaxed text-muted-foreground">
              {zh ? step.actualNoteZh : step.actualNoteEn}
            </p>
          </div>
        </div>

        {/* Verifier assertion footer */}
        <div className="border-t border-border pt-2.5 font-mono text-[11px] text-muted-foreground">
          <span className="text-foreground/70">{zh ? '验证器断言：' : 'Verifier assertion: '}</span>
          <span>{current.assertion}</span>
        </div>
      </div>
    </div>
  )
}
