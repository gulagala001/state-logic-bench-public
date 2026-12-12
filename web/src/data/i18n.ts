import type { Lang, QuadrantId, TaskStatus, TrackId } from '../types'
import { repo } from './tasks.json'

export const PROJECT_URL = `https://github.com/${repo}`

export const QUADRANT_LABELS: Record<QuadrantId, { en: string; zh: string; shortEn: string; shortZh: string }> = {
  client_interaction: {
    en: 'Client & Interaction',
    zh: '客户端与交互',
    shortEn: 'client',
    shortZh: '客户端',
  },
  business_collab_server: {
    en: 'Business & Collab Server',
    zh: '业务与协作服务',
    shortEn: 'business',
    shortZh: '业务服务',
  },
  system_tools_lang: {
    en: 'System Tools & Runtime',
    zh: '系统工具与运行时',
    shortEn: 'systems',
    shortZh: '系统工具',
  },
  distributed_physical_control: {
    en: 'Distributed & Network Control',
    zh: '分布式与网络控制',
    shortEn: 'distributed',
    shortZh: '分布式控制',
  },
}

export const TRACK_META: Record<
  TrackId,
  {
    code: string
    stage: string
    en: string
    zh: string
    shortEn: string
    shortZh: string
    cssVar: string
    verifierSummaryEn: string
    verifierSummaryZh: string
  }
> = {
  B: {
    code: 'Track B',
    stage: '0 → 1',
    en: 'Mechanism Design',
    zh: '机制设计',
    shortEn: 'Track B · 0→1',
    shortZh: 'Track B · 0→1',
    cssVar: 'var(--track-b)',
    verifierSummaryEn: 'Design stateful mechanisms from scratch behind a minimal event interface, verified by black-box invariants.',
    verifierSummaryZh: '从零设计有状态机制，仅约定最小事件接口，由黑盒不变量与模糊测试验收。',
  },
  C: {
    code: 'Track C',
    stage: '1 → 99',
    en: 'Engineering Implementation',
    zh: '工程实现',
    shortEn: 'Track C · 1→99',
    shortZh: 'Track C · 1→99',
    cssVar: 'var(--track-c)',
    verifierSummaryEn: 'Implement a production-ready concurrent, crash-safe service from a minimal prototype and concise intent.',
    verifierSummaryZh: '基于基础原型与简短需求完成工程实现，通过功能、并发隔离与 SIGKILL 崩溃恢复验收。',
  },
  A2: {
    code: 'Track A',
    stage: '99 → 100',
    en: 'Diagnosis & Repair',
    zh: '理解与修复',
    shortEn: 'Track A · A1∧A2',
    shortZh: 'Track A · A1∧A2',
    cssVar: 'var(--track-a2)',
    verifierSummaryEn: 'Explain the existing behavior (A1) and independently fix the reported bug without regressions (A2).',
    verifierSummaryZh: '理解真实开源项目的行为（A1），并在独立环境中修好故障且不引入回归（A2）。',
  },
}

export const STATUS_LABELS: Record<TaskStatus, { en: string; zh: string }> = {
  flagship: { en: 'Flagship', zh: '样板' },
  frozen_public: { en: 'Public', zh: '公开' },
}

export const CURATED_EXAMPLE_COPY: Record<string, { en: string; zh: string }> = {
  b21_agent_subagent_orchestration: {
    en: 'Design visibility, live steering, cancellation, crash cleanup, and parent reporting for a multi-agent runtime.',
    zh: '从零设计主子代理协作生命周期：可见性、实时干预、取消、崩溃清理与状态上报。',
  },
  b21_collab_doc_sync_engine: {
    en: 'Build an offline-first collaborative sync engine that preserves concurrent edits and converges after reconnects.',
    zh: '设计离线优先的协作文档同步引擎，保全并发编辑并在重连后确定性收敛。',
  },
  c21_subagent_runtime_service: {
    en: 'Turn a single-user prototype into a concurrent SQLite-backed HTTP service resilient to process crashes.',
    zh: '将单人原型加固为支持并发隔离、瞬时重试且耐 SIGKILL 重启的 HTTP+SQLite 服务。',
  },
  c21_order_fulfillment_saga_service: {
    en: 'Upgrade a checkout prototype into a durable saga coordinating inventory holds, payment capture, and compensation.',
    zh: '将下单原型升级为持久化 Saga 服务，协调库存预扣、扣款与失败补偿。',
  },
  a21_oss_apscheduler_schedule_lease_recovery: {
    en: 'Reconstruct schedule-lease transitions across memory and SQLite stores, then fix orphaned lease recovery.',
    zh: '还原内存与 SQLite 调度租约状态机，并修复重启后孤儿租约无法恢复的缺陷。',
  },
  a21_oss_redis_async_discard_close: {
    en: 'Reconstruct async connection and transaction discard lifecycles, then fix connection leaks on aborted pipelines.',
    zh: '还原异步连接与事务丢弃状态机，并修复异常管道退出路径下的连接泄漏。',
  },
}

export const COPY: Record<
  Lang,
  {
    nav: { blog: string; run: string; data: string; github: string }
    hero: {
      subtitle: string
      viewResults: string
      runBench: string
      exploreData: string
      stats: { active: string; total: string; languages: string; tracks: string }
    }
    editorial: {
      lead: string
      points: Array<{ title: string; body: string }>
      closing: string
    }
    examples: {
      heading: string
      viewAll: string
    }
    blogOutline: {
      heading: string
      open: string
      items: Array<{ num: string; title: string; desc: string; anchor: string }>
    }
    cta: {
      heading: string
      desc: string
      copyCmd: string
      copied: string
      githubBtn: string
    }
    footer: {
      left: string
      right: string
    }
  }
> = {
  en: {
    nav: { blog: 'Blog', run: 'Run', data: 'Data', github: 'GitHub' },
    hero: {
      subtitle: 'Can an agent handle a cancellation, recover after a crash and fix a bug without breaking existing behavior?',
      viewResults: 'View results',
      runBench: 'Run SLB',
      exploreData: 'Browse all tasks',
      stats: { active: 'active', total: 'public', languages: 'languages', tracks: 'tracks' },
    },
    editorial: {
      lead: 'A payment goes through, but its receipt never arrives. When the client retries, will the customer be charged twice? StateLogic-Bench tests decisions like these across three stages of development.',
      points: [
        {
          title: 'Three lifecycle stages',
          body: 'Covers 0→1 mechanism design, 1→99 engineering implementation, and 99→100 state modeling and bug fixing on real open-source repos.',
        },
        {
          title: 'Multi-language coverage',
          body: 'The 90 public tasks span Python, Go, TypeScript/JavaScript and Rust. Twelve private tasks are held out for separate checks.',
        },
        {
          title: 'Rolling 48',
          body: 'Each stage has 16 active tasks. The latest snapshot adds 12 and moves 12 to the archive, preserving all 42 retired tasks.',
        },
        {
          title: 'Executable checks',
          body: 'Verifiers check observable behavior. If the checker exhausts its budget, the result is INCONCLUSIVE.',
        },
      ],
      closing: 'Compare designs, see which programs survive a restart and check how often a successful patch comes with an accurate diagnosis.',
    },
    examples: {
      heading: 'Task Examples',
      viewAll: 'All tasks',
    },
    blogOutline: {
      heading: 'Read the full blog',
      open: 'Open',
      items: [
        { num: '01', title: 'Introduction', desc: 'Why evaluate state logic', anchor: 'introduction' },
        { num: '02', title: 'Benchmark Design', desc: 'Three stages across four languages', anchor: 'tasks' },
        { num: '03', title: 'Verification & Methodology', desc: 'Black-box invariants and isolation', anchor: 'methodology' },
        { num: '04', title: 'Results', desc: 'Where frontier models diverge', anchor: 'results' },
        { num: '05', title: 'Failure Analysis', desc: 'Recurring breakdown patterns', anchor: 'failure-analysis' },
        { num: '06', title: 'Limitations & Future Work', desc: 'Multi-trial stability and rotation', anchor: 'limitations' },
      ],
    },
    cta: {
      heading: 'Run StateLogic-Bench',
      desc: 'Export leak-free tasks, plug in any agent harness, and grade locally or in Docker.',
      copyCmd: 'Copy',
      copied: 'Copied',
      githubBtn: 'GitHub',
    },
    footer: {
      left: 'StateLogic-Bench v2027.03.0',
      right: '',
    },
  },
  zh: {
    nav: { blog: '博客', run: '运行', data: '题库', github: 'GitHub' },
    hero: {
      subtitle: '用户突然取消、进程意外重启、请求重复到达，AI 写的软件还能正常工作吗？',
      viewResults: '查看本期成绩',
      runBench: '运行 SLB',
      exploreData: '浏览全部题目',
      stats: { active: '活跃主榜', total: '公开题库', languages: '编程语言', tracks: '评测阶段' },
    },
    editorial: {
      lead: '付款成功，回执却丢了。用户再点一次，会不会被扣两次钱？StateLogic-Bench 用这类真实问题，分别考察 AI 在三个开发阶段的表现。',
      points: [
        {
          title: '三个工程阶段',
          body: '覆盖 0→1 机制设计、1→99 工程实现，以及 99→100 真实开源仓库的状态建模与 Bug 修复。',
        },
        {
          title: '多语言真实任务',
          body: '90 道公开题覆盖 Python、Go、TypeScript/JavaScript 和 Rust。另有 12 道私有题用于独立检验。',
        },
        {
          title: '滚动主榜',
          body: '每个阶段固定 16 题。这次换入 12 道新题，换出的 12 道与此前归档的 30 道一起保留。',
        },
        {
          title: '程序自动判分',
          body: '验证器检查程序实际行为。判分预算耗尽时，会标记为无法判定（INCONCLUSIVE）。',
        },
      ],
      closing: '分项结果能看出哪些程序在重启后仍能工作，以及模型修好故障时，是否也能准确解释故障。',
    },
    examples: {
      heading: '任务示例',
      viewAll: '全部题目',
    },
    blogOutline: {
      heading: '阅读完整博客',
      open: '打开全文',
      items: [
        { num: '01', title: '引言', desc: '为何端到端评测状态逻辑', anchor: 'introduction' },
        { num: '02', title: '题库与三阶段设计', desc: '0→1、1→99 与 99→100', anchor: 'tasks' },
        { num: '03', title: '验证与评测方法', desc: '黑盒不变量与防污染隔离', anchor: 'methodology' },
        { num: '04', title: '评测结果', desc: '前沿模型的真实分化', anchor: 'results' },
        { num: '05', title: '失败模式分析', desc: '三类高频失误复盘', anchor: 'failure-analysis' },
        { num: '06', title: '局限与后续工作', desc: '多次复测与题目轮换', anchor: 'limitations' },
      ],
    },
    cta: {
      heading: '本地运行 StateLogic-Bench',
      desc: '导出无泄露任务包，接入任意 Agent Harness，支持本地或 Docker 容器评分。',
      copyCmd: '复制',
      copied: '已复制',
      githubBtn: 'GitHub',
    },
    footer: {
      left: 'StateLogic-Bench v2027.03.0',
      right: '',
    },
  },
}
