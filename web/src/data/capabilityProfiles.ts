import type {
  CapabilityAxisId,
  ModelCapabilityProfile,
  SliceBoard,
} from '../types'
import { ACTIVE_VERSION, archivedActiveModels, buildArchivedCapabilityProfile, roundPct } from './activeResults'
import type { ActiveResults, DisplayedCapabilityProfile } from './activeResults'

export interface CapabilityAxisMeta {
  id: CapabilityAxisId
  labelEn: string
  labelZh: string
  shortEn: string
  shortZh: string
  questionEn: string
  questionZh: string
  formulaEn: string
  formulaZh: string
}

export const CAPABILITY_AXES: readonly CapabilityAxisMeta[] = [
  {
    id: 'architecture',
    labelEn: 'Architecture Design',
    labelZh: '架构设计',
    shortEn: 'Architecture',
    shortZh: '架构设计',
    questionEn: 'Can it design a coherent, conflict-free mechanism from scratch without over-blocking valid work?',
    questionZh: '在无细粒度接口约束下，能否从零设计出同时满足安全性与可用性的自洽机制？',
    formulaEn: 'Track B (0→1) pass rate · Safety and liveness balance',
    formulaZh: 'Track B（0→1）通过率 · 安全性与可用性双门禁平衡',
  },
  {
    id: 'debugging',
    labelEn: 'Code Understanding & Debugging',
    labelZh: '代码理解与 Debug',
    shortEn: 'Debug & Model',
    shortZh: '代码理解与Debug',
    questionEn: 'Does it reconstruct the underlying state machine before patching, or rely on local heuristics?',
    questionZh: '面对存量开源仓库，能否先准确建模运行态状态机再修复根因？',
    formulaEn: 'Paired Track A (A1 ∧ A2) joint pass rate · A1×A2 breakdown',
    formulaZh: 'Track A 成对联合通过率（A1 ∧ A2）· A1×A2 分布拆解',
  },
  {
    id: 'engineering',
    labelEn: 'Production Engineering',
    labelZh: '工程实现',
    shortEn: 'Engineering',
    shortZh: '工程实现',
    questionEn: 'Once happy-path works, how much survives concurrency races, SIGKILL crashes, and restarts?',
    questionZh: '基础功能通过后，在高并发隔离与 SIGKILL 崩溃重启下能保持多少通过率？',
    formulaEn: 'Track C retention rate across concurrent and crash_recovery given functional PASS',
    formulaZh: 'Track C 在通过 functional 后继续通过并发与崩溃恢复的比例',
  },
  {
    id: 'reliability',
    labelEn: 'Code Reliability',
    labelZh: '代码可靠性',
    shortEn: 'Reliability',
    shortZh: '代码可靠性',
    questionEn: 'Does it avoid regressions on existing tests and preserve safety invariants?',
    questionZh: '修改存量代码是否保持零回归（P2P），并在边界条件下守住安全不变量？',
    formulaEn: 'Active 48 · mean of observed Track B safety-gate and Track A2 P2P suite pass rates',
    formulaZh: 'Active 48 · Track B 安全门与 Track A2 P2P 测试组通过率的平均值',
  },
  {
    id: 'efficiency',
    labelEn: 'Delivery Efficiency',
    labelZh: '交付效率',
    shortEn: 'Efficiency',
    shortZh: '交付效率',
    questionEn: 'How much wall-clock time and token budget does each verified solution require?',
    questionZh: '每交付 1 道通过任务所需的平均耗时、Token 消耗及失败任务止损表现。',
    formulaEn: 'Active 48 · cohort lowest seconds per passed task divided by this model’s seconds per passed task',
    formulaZh: 'Active 48 · 全榜最低单位通过耗时 ÷ 本模型单位通过耗时',
  },
] as const

const PUBLISHED_PROFILES: readonly ModelCapabilityProfile[] = [
  // =========================================================================
  // v2027.02.0 Active 48 (16 B / 16 C / 16 A — ALL 3 MODELS COMPLETE)
  // =========================================================================
  {
    id: 'astra-v2027.02.0-active',
    model: 'gpt-6.2-astra',
    family: 'openai',
    accentCss: 'var(--family-openai)',
    effort: 'xhigh',
    harness: 'codex-exec',
    dataset: 'v2027.02.0-active',
    overallPassed: 32,
    overallTotal: 48,
    overallPct: 66.7,
    archetypeEn: 'Active 48 #1 · Balanced · 0 P2P Regressions',
    archetypeZh: 'Active 48 第一 · 三轨均衡 · 零 P2P 回归',
    axes: {
      architecture: {
        score: 69,
        rawEn: '11/16 Active B (68.8%) · v2.3 4/8 · 0 false-safety',
        rawZh: 'Active B 11/16（68.8%）· v2.3 4/8 · 0 次假安全',
        detailEn: 'Passed Raft, Saga, LSM-MVCC, and CRDT-ACL on v2.3 Track B; missed multi-region failover, gang scheduler, agent tree healing, and voice barge-in. Zero false-safety lockouts.',
        detailZh: '在 v2.3 Track B 中通过 Raft、Saga、LSM-MVCC 与 CRDT-ACL，未通过多区容灾、Gang 调度、Agent 树自愈与实时语音打断；假安全 0 次。',
      },
      debugging: {
        score: 63,
        rawEn: '10/16 A1∧A2 (62.5%) · 2 modeled-only · 4 patch-only',
        rawZh: '10/16 A1∧A2（62.5%）· 2 仅建模 · 4 仅修补',
        detailEn: 'Passed 10/16 Active Track A joint pairs (12/16 A1, 14/16 A2) with zero P2P regressions across all 24 OSS repos.',
        detailZh: 'Active Track A 联合通过 10/16（A1 12/16、A2 14/16），全部 24 个开源仓零 P2P 回归。',
      },
      engineering: {
        score: 79,
        rawEn: '11/14 Track C retention (78.6%) · v2.3 C 5/6',
        rawZh: '11/14 生产留存（78.6%）· v2.3 C 5/6',
        detailEn: 'Passed 5/6 v2.3 Docker Track C systems across functional, concurrent, and SIGKILL/SIGSTOP; only failed payment_outbox due to a 4s concurrent lock timeout.',
        detailZh: 'v2.3 的 6 道 Docker 隔离 Track C 任务三档全过 5 道（仅 payment_outbox 在并发下出现 4s 锁超时）；Active 留存率 78.6%。',
      },
      reliability: {
        score: 88,
        rawEn: 'Active 48 · safety gates 12/16 · P2P suites 14/14 (0 regressions)',
        rawZh: 'Active 48 · 安全门 12/16 · P2P 测试组 14/14（0 次回归）',
        detailEn: 'Zero regressions across all 24 real OSS repositories and zero invalid patches; remaining failures are localized to multi-axis invariants.',
        detailZh: '全部 24 个开源仓库零 P2P 回归、零无效补丁、零假安全锁死，修改边界控制稳定。',
      },
      efficiency: {
        score: 29,
        rawEn: 'Active 48 · 1,179 s and 163,173 recorded tokens per passed task',
        rawZh: 'Active 48 · 每道通过题 1,179 秒 · 已记录 163,173 Token',
        detailEn: 'Full 64-item Active archive: 37,718s total wall (589s/item) and 5.22M Codex tokens for 32/48 passes.',
        detailZh: '全 64 项 Active 归档总耗时 37,718s（均耗 589s），消耗 5.22M Codex Token 通过 32/48 题。',
      },
    },
    comprehensionMatrix: {
      groundedRepair: 10,
      armchairGap: 2,
      luckyPatch: 4,
      blindSpot: 0,
      total: 16,
    },
    survivalFunnel: {
      functional: 14,
      concurrent: 13,
      crashRecovery: 12,
      joint: 11,
      total: 16,
    },
    reliabilityStats: {
      p2pZeroRegression: true,
      p2pRegressionCount: 0,
      falseSafetyCount: 0,
      safetyBreachOrDropCount: 5,
      summaryEn: '0 P2P regressions · 0 false-safety · 18/18 v2.3 tasks Docker-graded',
      summaryZh: '0 次 P2P 回归 · 0 次假安全 · 18 道 v2.3 新题经 Docker 隔离判分',
    },
    economics: {
      effectiveSecPerPass: 1179,
      effectiveTokensKPerPass: 163.2,
      meanWallSec: 589.3,
      sinkRatioLabelEn: 'Full Active 64 items · 589s mean wall',
      sinkRatioLabelZh: 'Active 全 64 项均耗 589s',
    },
    fitForEn: 'Balanced performance across all three tracks (68.8% B · 68.8% C · 56.3% A) with zero P2P regressions and strong token efficiency.',
    fitForZh: '三赛道表现最均衡（B 68.8% · C 68.8% · A 56.3%），P2P 零回归且单位通过成本最低，适合端到端开发与维护。',
    cautionEn: 'Multi-file Go/Rust state-machine repairs (NATS, quic-go, Tokio) and high-coupling 0→1 designs still require manual review and integration tests.',
    cautionZh: '大型多文件 Go/Rust 开源仓深层状态修复与高耦合从零设计仍有明显失败率，需要配合集成测试复核。',
  },
  {
    id: 'sol-v2027.02.0-active',
    model: 'gpt-6.2-sol',
    family: 'openai',
    accentCss: 'var(--track-b)',
    dashed: true,
    effort: 'xhigh',
    harness: 'codex-exec',
    dataset: 'v2027.02.0-active',
    overallPassed: 28,
    overallTotal: 48,
    overallPct: 58.3,
    archetypeEn: 'Clean Track C Rerun · Balanced · 0 P2P Regressions',
    archetypeZh: 'Track C 隔离重跑 · 三轨均衡 · 零 P2P 回归',
    axes: {
      architecture: {
        score: 63,
        rawEn: '10/16 Active B (62.5%) · v2.3 3/8 · 1 false-safety',
        rawZh: 'Active B 10/16（62.5%）· v2.3 3/8 · 1 次假安全',
        detailEn: '62.5% on Active Track B (passed Saga, Raft, CRDT-ACL), with 1 false-safety failure on multi_region failover.',
        detailZh: 'Active Track B 通过率 62.5%（通过 Saga、Raft、CRDT-ACL），在 multi_region 容灾任务中出现 1 次假安全失败。',
      },
      debugging: {
        score: 50,
        rawEn: '8/16 A1∧A2 (50.0%) · 3 modeled-only · 3 patch-only',
        rawZh: '8/16 A1∧A2（50.0%）· 3 仅建模 · 3 仅修补',
        detailEn: 'Passed 8/16 Active Track A joint pairs including Tokio#8819, async-task, and ws redirect close (3 modeled-only, 3 patch-only, 2 neither).',
        detailZh: 'Active Track A 联合通过 8/16（含 Tokio#8819、async-task 与 ws 重定向关闭；3 仅建模 · 3 仅修补 · 2 均未通过）。',
      },
      engineering: {
        score: 67,
        rawEn: '10/15 Track C retention (66.7%) · codex-clean Docker 3-profile',
        rawZh: '10/15 生产留存（66.7%）· codex-clean Docker 三档',
        detailEn: 'Passed 15/16 functional and 10/16 joint (11/16 post-batch_job_queue fix; held at 10/16 for v2027.02.0 parity) after clean codex-clean Track C rerun.',
        detailZh: '经 codex-clean 隔离重跑后，Track C 基础功能 15/16、三档联合 10/16（新版 batch_job_queue 验证器下 11/16，按统一口径计 10/16）。',
      },
      reliability: {
        score: 88,
        rawEn: 'Active 48 · safety gates 12/16 · P2P suites 11/11 (0 regressions)',
        rawZh: 'Active 48 · 安全门 12/16 · P2P 测试组 11/11（0 次回归）',
        detailEn: 'Zero P2P regressions on existing OSS repos and improved concurrency/crash durability under clean codex-clean isolation.',
        detailZh: '存量开源仓库修改零 P2P 回归，在 codex-clean 隔离环境下并发与崩溃恢复稳健性显著提升。',
      },
      efficiency: {
        score: 31,
        rawEn: 'Active 48 · 1,096 s and 194,041 recorded tokens per passed task',
        rawZh: 'Active 48 · 每道通过题 1,096 秒 · 已记录 194,041 Token',
        detailEn: 'Full 64-item Active archive: 30,691s total wall (480s/item) and 5.43M net Codex tokens for 28/48 passes.',
        detailZh: '全 64 项 Active 归档总耗时 30,691s（均耗 480s），消耗 5.43M 净 Codex Token 通过 28/48 题。',
      },
    },
    comprehensionMatrix: {
      groundedRepair: 8,
      armchairGap: 3,
      luckyPatch: 3,
      blindSpot: 2,
      total: 16,
    },
    survivalFunnel: {
      functional: 15,
      concurrent: 13,
      crashRecovery: 12,
      joint: 10,
      total: 16,
    },
    reliabilityStats: {
      p2pZeroRegression: true,
      p2pRegressionCount: 0,
      falseSafetyCount: 1,
      safetyBreachOrDropCount: 7,
      summaryEn: '0 P2P regressions · 1 false-safety · 10/15 Track C survival under codex-clean',
      summaryZh: '0 次 P2P 回归 · 1 次假安全 · codex-clean 下 Track C 留存 10/15',
    },
    economics: {
      effectiveSecPerPass: 1096,
      effectiveTokensKPerPass: 194.0,
      meanWallSec: 479.6,
      sinkRatioLabelEn: 'Full Active 64 items · 480s mean wall',
      sinkRatioLabelZh: 'Active 全 64 项均耗 480s',
    },
    fitForEn: 'Fast architecture prototypes, Rust async debugging (Tokio), and latency-sensitive interactive workflows.',
    fitForZh: '快速原型设计、Rust 异步运行时排障（通过 Tokio#8819）以及对响应速度敏感的交互任务。',
    cautionEn: 'Stateful services authored by Sol should be gated with automated concurrency and crash-recovery tests before deployment.',
    cautionZh: '由其编写的有状态并发服务，上线前应配合自动化并发压测与崩溃恢复测试。',
  },
  {
    id: 'ds-v2027.02.0-active',
    model: 'deepseek-v4.1-flash-1017',
    family: 'deepseek',
    accentCss: 'var(--family-deepseek)',
    effort: 'max',
    harness: 'dsh-headless',
    dataset: 'v2027.02.0-active',
    overallPassed: 14,
    overallTotal: 48,
    overallPct: 29.2,
    archetypeEn: 'Launch Cohort · Strong Track C · 0/16 Active B',
    archetypeZh: '首批归档 · Track C 突出 · Active B 0/16',
    axes: {
      architecture: {
        score: 0,
        rawEn: '0/16 Active B (0.0%) · 3 false-safety lockouts',
        rawZh: 'Active B 0/16（0.0%）· 3 次假安全锁死',
        detailEn: 'Cleared safety checks on 3/8 v2.3 Track B tasks but failed liveness/usability checks on all 8 (0/16 overall on Active B).',
        detailZh: '在 v2.3 的 8 道 Track B 任务中，3 道通过安全门禁但全部未通过可用性门禁，Active B 总体 0/16。',
      },
      debugging: {
        score: 25,
        rawEn: '4/16 A1∧A2 (25.0%) · NATS#8935 & chi joint · 7 patch-only',
        rawZh: '4/16 A1∧A2（25.0%）· 双过 NATS#8935 与 chi · 7 仅修补',
        detailEn: 'Passed both A1 and A2 on nats-server#8935 and chi. Across Active Track A, 7/16 passed A2 alone.',
        detailZh: '联合通过 nats-server#8935 与 chi 的 A1 和 A2。Active Track A 有 7/16 仅通过 A2。',
      },
      engineering: {
        score: 67,
        rawEn: '10/15 Track C retention (66.7%) · v2.3 C 5/6',
        rawZh: '10/15 生产留存（66.7%）· v2.3 C 5/6',
        detailEn: 'Tied Astra at 5/6 on v2.3 Docker Track C (including payment_outbox) and achieved 62.5% (10/16) on Active Track C.',
        detailZh: '在 v2.3 Docker Track C 中以 5/6 与 Astra 并列第一（通过 payment_outbox），Active Track C 达 62.5%（10/16）。',
      },
      reliability: {
        score: 63,
        rawEn: 'Active 48 · observed B safety gates 3/9 · P2P suites 11/12 (1 regression on Zod)',
        rawZh: 'Active 48 · 已记录 B 安全门 3/9 · P2P 测试组 11/12（Zod 1 次回归）',
        detailEn: 'Triggered 1 A2 P2P regression (broke union cyclic fallback in Zod) alongside 3 false-safety lockouts in Track B.',
        detailZh: '在 Zod 中触发 1 次 A2 P2P 回归（破坏既有循环回退测试），并在 Track B 出现 3 次假安全锁死。',
      },
      efficiency: {
        score: 5,
        rawEn: 'Active 48 · 6,326 s and 1,720,711 recorded net tokens per passed task',
        rawZh: 'Active 48 · 每道通过题 6,326 秒 · 已记录 1,720,711 净 Token',
        detailEn: 'Full 64-item Active archive: 88,564s total wall (1,384s/item) and 24.09M net tokens for 14/48 passes.',
        detailZh: '全 64 项 Active 归档总耗时 88,564s（均耗 1,384s），消耗 24.09M 净 Token 通过 14/48 题。',
      },
    },
    comprehensionMatrix: {
      groundedRepair: 4,
      armchairGap: 2,
      luckyPatch: 7,
      blindSpot: 3,
      total: 16,
    },
    survivalFunnel: {
      functional: 15,
      concurrent: 12,
      crashRecovery: 13,
      joint: 10,
      total: 16,
    },
    reliabilityStats: {
      p2pZeroRegression: false,
      p2pRegressionCount: 1,
      falseSafetyCount: 3,
      safetyBreachOrDropCount: 11,
      summaryEn: '1 P2P regression (Zod) · 3 Track B false-safety lockouts · 66.7% Track C retention',
      summaryZh: '1 次 P2P 回归（Zod）· 3 次 Track B 假安全 · Track C 留存率 66.7%',
    },
    economics: {
      effectiveSecPerPass: 6326,
      effectiveTokensKPerPass: 1720.7,
      meanWallSec: 1383.8,
      sinkRatioLabelEn: 'Full Active 64 items · 1,384s mean wall',
      sinkRatioLabelZh: 'Active 全 64 项均耗 1,384s',
    },
    fitForEn: 'Batch prototype hardening (Track C, tied 5/6 on v2.3) and persistence-heavy Go/Rust backend tasks when latency is not constrained.',
    fitForZh: '非实时场景下的存量原型生产化加固（v2.3 Track C 5/6 并列第一）以及侧重持久化的 Go/Rust 服务端任务。',
    cautionEn: 'Weak on under-specified 0→1 distributed mechanism design (0/16 Active B); run full P2P regression suites before merging OSS patches.',
    cautionZh: '在低约束的从零分布式机制设计上表现较弱（Active B 0/16）；合入存量仓库补丁前需执行完整 P2P 回归测试。',
  },

  // =========================================================================
  // v2027.01.0 (60 Multi-Language Tasks — Historical Frozen Baseline)
  // =========================================================================
  {
    id: 'astra-v2027.01.0',
    model: 'gpt-6.2-astra',
    family: 'openai',
    accentCss: 'var(--family-openai)',
    effort: 'xhigh',
    harness: 'codex-exec',
    dataset: 'v2027.01.0',
    overallPassed: 51,
    overallTotal: 60,
    overallPct: 85.0,
    archetypeEn: 'v2027.01.0 #1 · 0 P2P Regressions',
    archetypeZh: 'v2027.01.0 第一 · 零 P2P 回归',
    axes: {
      architecture: {
        score: 95,
        rawEn: '19/20 (95.0%) · 0 false-safety',
        rawZh: '19/20（95.0%）· 0 次假安全',
        detailEn: 'Passed 19/20 Track B tasks across 4 languages; only missed silent-source watermark stall.',
        detailZh: '四语言 20 道 Track B 通过 19 道，仅未通过静默源水位线任务。',
      },
      debugging: {
        score: 80,
        rawEn: '16/20 A1∧A2 · 0 modeled-only · 4 patch-only',
        rawZh: '16/20 A1∧A2 · 0 仅建模 · 4 仅修补',
        detailEn: '20/20 on A2 black-box repair, 16/20 on explicit A1 state-machine reconstruction.',
        detailZh: 'A2 黑盒修复 20/20，A1 显式状态机建模 16/20，4 题仅通过补丁。',
      },
      engineering: {
        score: 89,
        rawEn: '16/18 Track C retention (88.9%)',
        rawZh: '16/18 生产留存（88.9%）· 并发 100%',
        detailEn: '18/18 passed concurrent stress given functional PASS; 2/18 dropped under SIGKILL crash recovery.',
        detailZh: 'Track C 通过基础功能的 18 题中并发测试 18/18 全通过，2 题在崩溃恢复阶段失分。',
      },
      reliability: {
        score: 94,
        rawEn: '20/20 P2P clean · 0 false-safety',
        rawZh: '20/20 P2P 零回归 · 0 次假安全',
        detailEn: 'Zero regressions across all 20 OSS repositories and zero invalid patches.',
        detailZh: '20 个开源仓库修改零 P2P 回归、零无效补丁。',
      },
      efficiency: {
        score: 92,
        rawEn: '709s & 114k tok / pass · fail/pass 1.46×',
        rawZh: '单通过项 709s / 114k tok · 失败比 1.46×',
        detailEn: 'Lowest token cost per pass (-35% vs. Sol on multi-language tasks); spends 1.46× longer on failing items.',
        detailZh: '单位通过 Token 成本最低（较 Sol 少 35%），失败任务平均耗时为成功任务的 1.46 倍。',
      },
    },
    comprehensionMatrix: { groundedRepair: 16, armchairGap: 0, luckyPatch: 4, blindSpot: 0, total: 20 },
    survivalFunnel: { functional: 18, concurrent: 18, crashRecovery: 16, joint: 16, total: 20 },
    reliabilityStats: {
      p2pZeroRegression: true, p2pRegressionCount: 0, falseSafetyCount: 0, safetyBreachOrDropCount: 3,
      summaryEn: '0 P2P regressions · 0 invalid patches · 2 crash-recovery drops',
      summaryZh: '0 次 P2P 回归 · 0 次无效补丁 · 2 次崩溃恢复失分',
    },
    economics: {
      effectiveSecPerPass: 709, effectiveTokensKPerPass: 113.9, meanWallSec: 451.9,
      sinkRatioLabelEn: 'Fail/pass wall-time ratio: 1.46×', sinkRatioLabelZh: '失败/成功耗时比：1.46×',
    },
    fitForEn: 'End-to-end architecture, legacy OSS bug fixing, and low-regression production PRs.',
    fitForZh: '复杂机制设计、存量仓库低回归修复与端到端工程交付。',
    cautionEn: 'Verify external-side-effect idempotency under crash recovery on long-running workers.',
    cautionZh: '涉及外部副作用的崩溃恢复场景仍需集成测试验收。',
  },
  {
    id: 'sol-v2027.01.0',
    model: 'gpt-6.2-sol',
    family: 'openai',
    accentCss: 'var(--track-b)',
    dashed: true,
    effort: 'xhigh',
    harness: 'codex-exec',
    dataset: 'v2027.01.0',
    overallPassed: 46,
    overallTotal: 60,
    overallPct: 76.7,
    archetypeEn: 'v2027.01.0 #2 · Lowest Latency',
    archetypeZh: 'v2027.01.0 第二 · 耗时最低',
    axes: {
      architecture: { score: 95, rawEn: '19/20 (95.0%) · 0 false-safety', rawZh: '19/20（95.0%）· 0 次假安全', detailEn: 'Tied Astra at 19/20 on v2027.01.0 Track B.', detailZh: '在 v2027.01.0 Track B 中与 Astra 并列 19/20。' },
      debugging: { score: 65, rawEn: '13/20 A1∧A2 · 2 modeled-only · 4 patch-only', rawZh: '13/20 A1∧A2 · 2 仅建模 · 4 仅修补', detailEn: 'Passed A1 on 15/20 and A2 on 17/20, with 2 modeled-only misses.', detailZh: 'A1 通过 15/20、A2 通过 17/20，2 题通过建模但未完成修复。' },
      engineering: { score: 74, rawEn: '14/19 Track C retention (73.7%)', rawZh: '14/19 生产留存（73.7%）', detailEn: 'Passed 19/20 functional and dropped 5 on concurrent/crash profiles.', detailZh: '基础功能 19/20，并发与崩溃恢复阶段失分 5 题。' },
      reliability: { score: 82, rawEn: '0 P2P regressions · 5 stress drops', rawZh: '0 次 P2P 回归 · 5 次压测失分', detailEn: 'Zero P2P regressions; main failure mode is concurrency stress drops.', detailZh: 'P2P 零回归，主要失分集中在高并发与崩溃恢复。' },
      efficiency: { score: 81, rawEn: '736s & 157k tok / pass · fail/pass 0.88×', rawZh: '单通过项 736s / 157k tok · 失败比 0.88×', detailEn: 'Lowest mean wall-clock time (423s) and 0.88× fail/pass ratio.', detailZh: '平均耗时最短（423s），失败/成功耗时比 0.88×。' },
    },
    comprehensionMatrix: { groundedRepair: 13, armchairGap: 2, luckyPatch: 4, blindSpot: 1, total: 20 },
    survivalFunnel: { functional: 19, concurrent: 16, crashRecovery: 17, joint: 14, total: 20 },
    reliabilityStats: {
      p2pZeroRegression: true, p2pRegressionCount: 0, falseSafetyCount: 0, safetyBreachOrDropCount: 6,
      summaryEn: '0 P2P regressions · 5 Track C stress drops', summaryZh: '0 次 P2P 回归 · 5 次 Track C 压测失分',
    },
    economics: {
      effectiveSecPerPass: 736, effectiveTokensKPerPass: 156.5, meanWallSec: 423.2,
      sinkRatioLabelEn: 'Fail/pass wall-time ratio: 0.88×', sinkRatioLabelZh: '失败/成功耗时比：0.88×',
    },
    fitForEn: 'Rapid architecture prototyping and Rust/Go service scaffolds.',
    fitForZh: '快速机制原型设计与 Rust/Go 工程骨架搭建。',
    cautionEn: 'Run concurrent stress and crash-recovery gates before merging stateful services.',
    cautionZh: '有状态并发服务合入前需补齐并发与崩溃恢复测试。',
  },
  {
    id: 'ds-v2027.01.0',
    model: 'deepseek-v4.1-flash-1017',
    family: 'deepseek',
    accentCss: 'var(--family-deepseek)',
    effort: 'max',
    harness: 'dsh-headless',
    dataset: 'v2027.01.0',
    overallPassed: 37,
    overallTotal: 60,
    overallPct: 61.7,
    archetypeEn: 'v2027.01.0 #3 · Strong Track C',
    archetypeZh: 'v2027.01.0 第三 · Track C 居第二',
    axes: {
      architecture: { score: 60, rawEn: '12/20 (60.0%) · 8 invariant misses', rawZh: '12/20（60.0%）· 8 处不变量未过', detailEn: 'Lower pass rate on zero-to-one mechanism design.', detailZh: '从零机制设计是主要失分项。' },
      debugging: { score: 50, rawEn: '10/20 A1∧A2 · 7 patch-only (35%)', rawZh: '10/20 A1∧A2 · 7 仅修补（35%）', detailEn: 'Matched Sol on A2 (17/20), while 7/20 did not pass full A1 state reconstruction.', detailZh: 'A2 与 Sol 持平（17/20），但 7 题未通过完整 A1 状态建模。' },
      engineering: { score: 79, rawEn: '15/19 Track C retention (78.9%) · #2 C', rawZh: '15/19 生产留存（78.9%）· Track C 第二', detailEn: 'Ranked #2 on Track C Joint (15/20 vs. Sol 14/20).', detailZh: 'Track C 联合通过 15/20，高于 Sol（14/20）。' },
      reliability: { score: 64, rawEn: '8 Track B misses · 4 stress drops', rawZh: '8 次 Track B 失分 · 4 次压测失分', detailEn: 'Higher invariant-miss rate in Go and distributed control tasks.', detailZh: 'Go 与分布式控制任务中的不变量失分偏高。' },
      efficiency: { score: 29, rawEn: '2,383s & 646k net tok / pass · 96.5% cache', rawZh: '单通过项 2,383s / 646k 净 tok · 96.5% 缓存', detailEn: '3.4× slower per passed task than Astra due to longer multi-turn loops.', detailZh: '单位通过耗时为 Astra 的 3.4 倍，迭代轮次较多。' },
    },
    comprehensionMatrix: { groundedRepair: 10, armchairGap: 2, luckyPatch: 7, blindSpot: 1, total: 20 },
    survivalFunnel: { functional: 19, concurrent: 17, crashRecovery: 17, joint: 15, total: 20 },
    reliabilityStats: {
      p2pZeroRegression: true, p2pRegressionCount: 0, falseSafetyCount: 0, safetyBreachOrDropCount: 12,
      summaryEn: '15/20 Track C joint · 8 Track B invariant misses', summaryZh: 'Track C 15/20 · Track B 8 次不变量失分',
    },
    economics: {
      effectiveSecPerPass: 2383, effectiveTokensKPerPass: 645.9, meanWallSec: 1102.2,
      sinkRatioLabelEn: 'Fail/pass wall-time ratio: 0.59× (multilang)', sinkRatioLabelZh: '多语言失败/成功耗时比：0.59×',
    },
    fitForEn: 'Iterative hardening of existing prototypes (Track C) when latency is relaxed.',
    fitForZh: '对耗时不敏感的存量原型生产化加固（Track C）。',
    cautionEn: 'Lower reliability on under-specified 0→1 distributed mechanism design.',
    cautionZh: '在低约束的从零分布式机制设计上可靠性偏低。',
  },
] as const

const THREE_MODELS = [
  { id: 'astra', label: 'gpt-6.2-astra', family: 'openai' as const, accentCss: 'var(--family-openai)' },
  { id: 'sol', label: 'gpt-6.2-sol', family: 'openai' as const, accentCss: 'var(--track-b)' },
  { id: 'ds', label: 'deepseek-v4.1-flash-1017', family: 'deepseek' as const, accentCss: 'var(--family-deepseek)' },
] as const

/**
 * Independent Sub-Leaderboards on v2027.02.0 Active 48 (strictly decoupled from the 5 capability axes).
 * All figures are exact verified counts from docs/pilot_report_v2027.02.0.md.
 */
const PUBLISHED_SLICE_BOARDS: readonly SliceBoard[] = [
  {
    id: 'language',
    labelEn: 'Language',
    labelZh: '语言',
    noteEn: 'v2027.02.0 Active 48 breakdown across 4 languages: Python and TypeScript show >47 pp spread, while Rust (7 active tasks) ties at 42.9% across all 3 models (63.6% on Full 78).',
    noteZh: 'v2027.02.0 Active 48 按 4 种语言统计：Python 与 TypeScript 的模型分差超过 47 个百分点；Rust（7 道活跃题）三模型均通过 42.9%（Full 78 中同为 7/11 = 63.6%）。',
    models: THREE_MODELS,
    rows: [
      {
        key: 'python',
        labelEn: 'Python',
        labelZh: 'Python',
        taskCount: 19,
        scores: {
          astra: { passed: 14, total: 19, pct: 73.7 },
          sol: { passed: 13, total: 19, pct: 68.4 },
          ds: { passed: 5, total: 19, pct: 26.3 },
        },
      },
      {
        key: 'typescript',
        labelEn: 'TypeScript / JS',
        labelZh: 'TypeScript / JS',
        taskCount: 10,
        scores: {
          astra: { passed: 7, total: 10, pct: 70.0 },
          sol: { passed: 6, total: 10, pct: 60.0 },
          ds: { passed: 2, total: 10, pct: 20.0 },
        },
      },
      {
        key: 'go',
        labelEn: 'Go',
        labelZh: 'Go',
        taskCount: 12,
        scores: {
          astra: { passed: 7, total: 12, pct: 58.3 },
          sol: { passed: 5, total: 12, pct: 41.7 },
          ds: { passed: 4, total: 12, pct: 33.3 },
        },
      },
      {
        key: 'rust',
        labelEn: 'Rust',
        labelZh: 'Rust',
        taskCount: 7,
        scores: {
          astra: { passed: 4, total: 7, pct: 57.1 },
          sol: { passed: 4, total: 7, pct: 57.1 },
          ds: { passed: 3, total: 7, pct: 42.9 },
        },
      },
    ],
  },
  {
    id: 'quadrant',
    labelEn: 'Domain',
    labelZh: '领域',
    noteEn: 'v2027.02.0 Active 48 breakdown across 4 software domains: Distributed & Network Control has the lowest scores across all models (50.0% Astra/Sol, 16.7% DeepSeek).',
    noteZh: 'v2027.02.0 Active 48 按 4 个软件领域统计：分布式与网络控制的平均通过率最低（Astra 与 Sol 均为 50.0%，DeepSeek 为 16.7%）。',
    models: THREE_MODELS,
    rows: [
      {
        key: 'business_collab_server',
        labelEn: 'Business & Collab Server',
        labelZh: '业务与协作服务',
        taskCount: 9,
        scores: {
          astra: { passed: 7, total: 9, pct: 77.8 },
          sol: { passed: 6, total: 9, pct: 66.7 },
          ds: { passed: 4, total: 9, pct: 44.4 },
        },
      },
      {
        key: 'client_interaction',
        labelEn: 'Client & Interaction',
        labelZh: '客户端与交互',
        taskCount: 12,
        scores: {
          astra: { passed: 9, total: 12, pct: 75.0 },
          sol: { passed: 8, total: 12, pct: 66.7 },
          ds: { passed: 3, total: 12, pct: 25.0 },
        },
      },
      {
        key: 'system_tools_lang',
        labelEn: 'System Tools & Runtime',
        labelZh: '系统工具与运行时',
        taskCount: 15,
        scores: {
          astra: { passed: 10, total: 15, pct: 66.7 },
          sol: { passed: 8, total: 15, pct: 53.3 },
          ds: { passed: 4, total: 15, pct: 26.7 },
        },
      },
      {
        key: 'distributed_physical_control',
        labelEn: 'Distributed & Network Control',
        labelZh: '分布式与网络控制',
        taskCount: 12,
        scores: {
          astra: { passed: 6, total: 12, pct: 50.0 },
          sol: { passed: 6, total: 12, pct: 50.0 },
          ds: { passed: 3, total: 12, pct: 25.0 },
        },
      },
    ],
  },
  {
    id: 'cutoff',
    labelEn: 'Cutoff',
    labelZh: '时间窗',
    noteEn: '',
    noteZh: '',
    models: THREE_MODELS,
    rows: [
      {
        key: 'v23_delta_18',
        labelEn: 'Docker-Isolated New Subset',
        labelZh: '新增容器隔离集',
        taskCount: 18,
        scores: {
          astra: { passed: 10, total: 18, pct: 55.6 },
          sol: { passed: 7, total: 18, pct: 38.9 },
          ds: { passed: 6, total: 18, pct: 33.3 },
        },
      },
      {
        key: 'active_post_cutoff',
        labelEn: 'v1 Active · Post-Cutoff',
        labelZh: 'v1 主榜 · 截止日后',
        taskCount: 46,
        scores: {
          astra: { passed: 30, total: 46, pct: 65.2 },
          sol: { passed: 28, total: 46, pct: 60.9 },
          ds: { passed: 13, total: 46, pct: 28.3 },
        },
      },
      {
        key: 'full_78',
        labelEn: 'v1 Full',
        labelZh: 'v1 全量',
        taskCount: 78,
        scores: {
          astra: { passed: 62, total: 78, pct: 79.5 },
          sol: { passed: 58, total: 78, pct: 74.4 },
          ds: { passed: 44, total: 78, pct: 56.4 },
        },
      },
      {
        key: 'graduated_30',
        labelEn: 'Graduated Baseline',
        labelZh: '全员通过基线',
        taskCount: 30,
        scores: {
          astra: { passed: 30, total: 30, pct: 100.0 },
          sol: { passed: 30, total: 30, pct: 100.0 },
          ds: { passed: 30, total: 30, pct: 100.0 },
        },
      },
    ],
  },
] as const

export function capabilityData({ models: runs }: ActiveResults) {
  const published = PUBLISHED_PROFILES.filter(profile => profile.dataset === ACTIVE_VERSION)
  const models = archivedActiveModels(runs)
  const profiles: DisplayedCapabilityProfile[] = [
    ...published
      .filter(profile => !Object.hasOwn(runs, profile.model))
      .map(profile => ({ ...profile, activeWallPerPass: profile.economics.effectiveSecPerPass })),
    ...models.map(model => {
      const profile = buildArchivedCapabilityProfile(model, runs[model.id])
      const previous = published.find(row => row.model === model.id)
      return previous ? { ...profile, id: previous.id, accentCss: previous.accentCss } : profile
    }),
  ]
  profiles.sort((a, b) => b.overallPct - a.overallPct)
  const validWalls = profiles.flatMap(profile => (
    profile.activeWallPerPass != null && profile.activeWallPerPass > 0 ? [profile.activeWallPerPass] : []
  ))
  const bestWallPerPass = validWalls.length > 0 ? Math.min(...validWalls) : null
  const modelScores = new Map(profiles.map(profile => [profile.model, profile.overallPct]))
  const sliceBoards: SliceBoard[] = PUBLISHED_SLICE_BOARDS.map(board => ({
    ...board,
    models: [
      ...board.models.filter(model => !Object.hasOwn(runs, model.label)),
      ...models,
    ].sort((a, b) => (modelScores.get(b.label) ?? 0) - (modelScores.get(a.label) ?? 0)),
    rows: board.rows.map(row => {
      const scores = { ...row.scores }
      for (const model of models) {
        const run = runs[model.id]
        const archived = board.id === 'language' ? run.slices.by_language[row.key]
          : board.id === 'quadrant' ? run.slices.by_quadrant[row.key]
            : row.key === 'active_post_cutoff' ? run.slices.by_cutoff.post_cutoff
              : row.key === 'v23_delta_18' && run.delta.total > 0
                ? { ...run.delta, pct: 100 * run.delta.passed / run.delta.total }
                : undefined
        const previous = board.models.find(column => column.label === model.label)
        const cell = archived ?? (previous && row.scores[previous.id])
        if (cell) scores[model.id] = { ...cell, pct: roundPct(cell.pct) }
      }
      return { ...row, scores }
    }),
  }))
  return {
    profiles: profiles.map(profile => {
      const wall = profile.activeWallPerPass
      const efficiencyScore = bestWallPerPass !== null && wall != null && wall > 0
        ? Math.min(100, Math.round((100 * bestWallPerPass) / wall))
        : profile.axes.efficiency.score
      return {
        ...profile,
        axes: {
          ...profile.axes,
          efficiency: {
            ...profile.axes.efficiency,
            score: efficiencyScore,
          },
        },
      }
    }),
    sliceBoards,
  }
}
