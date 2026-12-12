import data from './activeResults.json'
import type { CapabilityAxisId, LeaderboardEntry, ModelCapabilityProfile, ModelFamily, SliceCell, TrackFilter } from '../types'
import type { Price } from './modelCosts'
import type { ActiveCohortPsychometrics } from './psychometrics'

export const ACTIVE_VERSION = 'v2027.02.0-active' as const

export interface ModelUsage {
  covered: number
  total: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens?: number
  codex_unsplit_tokens?: number
}

interface ArchivedRun {
  model?: string
  family: ModelFamily
  effort: string
  harness: string
  isolation: LeaderboardEntry['isolation']
  officialEligible: boolean
  averageGateDepth: number
  overall: SliceCell & {
    by_track: {
      B: SliceCell
      A: SliceCell & { a1_passed: number; a2_passed: number }
      C: SliceCell & { functional_passed: number; concurrent_given_func: number; crash_given_func: number }
    }
  }
  axes: {
    architecture_design: { gate1_safety_passed: number; total: number; false_safety_count: number }
    code_understanding_debugging: {
      grounded_repair: number; armchair_gap: number; lucky_patch: number; blind_spot: number; total: number
    }
    production_engineering: { track_c_survival_pct: number | null }
    code_reliability: {
      p2p_regression_count: number
      a2_inconclusive: number
      safety_gate_integrity_pct: number | null
      p2p_suites_passed?: number
      p2p_suites_total?: number
    }
    delivery_efficiency: {
      total_wall_seconds?: number | null
      mean_wall_seconds: number | null
      effective_wall_per_pass: number | null
      effective_net_tokens_per_pass: number | null
    }
  }
  slices: Record<'by_language' | 'by_quadrant' | 'by_cutoff', Partial<Record<string, SliceCell>>>
  delta: Pick<SliceCell, 'passed' | 'total'>
  usage: Record<TrackFilter, ModelUsage>
}

export type DisplayedCapabilityProfile = Pick<ModelCapabilityProfile,
  'id' | 'model' | 'family' | 'accentCss' | 'dashed' | 'effort' | 'dataset' |
  'overallPassed' | 'overallTotal' | 'overallPct' | 'comprehensionMatrix' | 'survivalFunnel'
> & {
  axes: Record<CapabilityAxisId, { score: number | null; rawEn: string; rawZh: string }>
  inconclusiveA2?: number
  activeWallPerPass?: number | null
}

export type ActiveRuns = Record<string, ArchivedRun>
export interface ComparisonMetrics {
  safetyPassed: number
  safetyTotal: number
  p2pPassed: number
  p2pTotal: number
  passed: number
  wallSeconds: number | null
  tokenItems: number
  totalItems: number
  totalTokens: number | null
}

export interface ActiveResults {
  snapshotSha256: string
  models: ActiveRuns
  comparison?: Record<string, ComparisonMetrics>
  prices?: Partial<Record<string, Price>>
  psychometrics?: ActiveCohortPsychometrics | null
}

export const BUNDLED_ACTIVE_RESULTS = data as ActiveResults
const accentColors = ['var(--track-c)', 'var(--track-a)', 'var(--brand)', 'var(--pass)']
export const archivedActiveModels = (runs: ActiveRuns) => Object.entries(runs)
  .sort(([a], [b]) => a.localeCompare(b))
  .map(([key, run], index) => {
    const model = run.model ?? key
    return {
      id: key,
      label: key === model ? model : `${model} (${run.effort})`,
      family: run.family,
      accentCss: accentColors[index % accentColors.length],
    }
  })

export const roundPct = (pct: number) => Math.round(pct * 10) / 10
const count = new Intl.NumberFormat('en-US')
const formatCount = (n: number) => count.format(n)
const formatMetric = (n: number | null, unit: string) => n === null ? '—' : `${formatCount(n)} ${unit}`

export function buildArchivedLeaderboardEntry(key: string, run: ArchivedRun): LeaderboardEntry {
  const { overall, usage, axes } = run
  const token = usage.all
  const split = token.codex_unsplit_tokens ?? 0
  const total = token.input_tokens + token.output_tokens + split
  const coverage = `${token.covered}/${token.total}`
  const tokenBreakdown = split
    ? `${coverage} items recorded · ${formatCount(total)} tokens`
    : `${coverage} items recorded · ${formatCount(token.input_tokens)} uncached input · ${formatCount(token.output_tokens)} output · ${formatCount(token.cache_read_tokens)} cache reads`
  const tokenBreakdownZh = split
    ? `${coverage} 项有用量记录，共 ${formatCount(total)} Token`
    : `${coverage} 项有用量记录，未缓存输入 ${formatCount(token.input_tokens)}，输出 ${formatCount(token.output_tokens)}，缓存读取 ${formatCount(token.cache_read_tokens)}。`
  const { B, C, A } = overall.by_track
  return {
    id: `${ACTIVE_VERSION}-${key}`,
    model: run.model ?? key,
    activeRunKey: key,
    family: run.family,
    effort: run.effort,
    roleTag: 'Active',
    roleTagZh: '主榜',
    harness: run.harness,
    isolation: run.isolation,
    official_eligible: run.officialEligible,
    version: ACTIVE_VERSION,
    scoreFull: roundPct(overall.pct),
    ciPct: null,
    scorePostCutoff: roundPct(run.slices.by_cutoff.post_cutoff?.pct ?? overall.pct),
    avgSolveSeconds: Math.round(axes.delivery_efficiency.mean_wall_seconds ?? 0),
    avgTokens: token.covered ? Math.round(total / token.covered) : null,
    totalTokens: token.covered ? total : null,
    tokenBreakdown: token.covered ? tokenBreakdown : undefined,
    tokenBreakdownZh: token.covered ? tokenBreakdownZh : undefined,
    avgGateDepth: run.averageGateDepth,
    tasksEvaluated: overall.total,
    scopeLabel: `${overall.total} Active tasks`,
    scopeLabelZh: `${overall.total} 道主榜题`,
    tracks: {
      B: { passed: B.passed, total: B.total, pct: roundPct(B.pct) },
      C: { passed: C.passed, total: C.total, pct: roundPct(C.pct) },
      A2: { passed: A.passed, total: A.total, pct: roundPct(A.pct) },
    },
    diagnosticNote: '',
    diagnosticNoteZh: '',
  }
}

export function buildArchivedCapabilityProfile(model: ReturnType<typeof archivedActiveModels>[number], run: ArchivedRun): DisplayedCapabilityProfile {
  const { overall, axes } = run
  const { A, B, C } = overall.by_track
  const a = axes.code_understanding_debugging
  const reliability = axes.code_reliability
  const efficiency = axes.delivery_efficiency
  const regressions = reliability.p2p_regression_count
  const safetyPassed = axes.architecture_design.gate1_safety_passed
  const safetyTotal = axes.architecture_design.total
  const p2pPassed = reliability.p2p_suites_passed ?? Math.max(0, A.total - reliability.a2_inconclusive - regressions)
  const p2pTotal = reliability.p2p_suites_total ?? Math.max(0, A.total - reliability.a2_inconclusive)
  const reliabilityScore = safetyTotal > 0 && p2pTotal > 0
    ? Math.round(50 * (safetyPassed / safetyTotal + p2pPassed / p2pTotal))
    : null
  const wallPerPass = formatMetric(efficiency.effective_wall_per_pass, 's')
  const tokensPerPass = formatMetric(efficiency.effective_net_tokens_per_pass, 'tokens')
  return {
    id: model.id,
    model: model.label,
    family: model.family,
    accentCss: model.accentCss,
    dashed: true,
    effort: run.effort,
    dataset: ACTIVE_VERSION,
    overallPassed: overall.passed,
    overallTotal: overall.total,
    overallPct: roundPct(overall.pct),
    activeWallPerPass: efficiency.effective_wall_per_pass,
    axes: {
      architecture: { score: Math.round(B.pct), rawEn: `${B.passed}/${B.total} passed`, rawZh: `通过 ${B.passed}/${B.total}` },
      debugging: { score: Math.round(A.pct), rawEn: `${A.passed}/${A.total} passed both parts`, rawZh: `A1 和 A2 均通过 ${A.passed}/${A.total}` },
      engineering: {
        score: axes.production_engineering.track_c_survival_pct === null ? null : Math.round(axes.production_engineering.track_c_survival_pct),
        rawEn: `${C.passed}/${C.functional_passed} passed all three profiles after functional PASS`,
        rawZh: `通过基础功能的题中，${C.passed}/${C.functional_passed} 三档全过`,
      },
      reliability: {
        score: reliabilityScore,
        rawEn: `Active 48 · safety gates ${safetyPassed}/${safetyTotal} · P2P suites ${p2pPassed}/${p2pTotal} (${regressions} regressions)`,
        rawZh: `Active 48 · 安全门 ${safetyPassed}/${safetyTotal} · P2P 测试组 ${p2pPassed}/${p2pTotal}（${regressions} 次回归）`,
      },
      efficiency: {
        score: null,
        rawEn: `Active 48 · ${wallPerPass} and ${tokensPerPass} recorded per passed task`,
        rawZh: `Active 48 · 每道通过题 ${wallPerPass} · 已记录 ${tokensPerPass}`,
      },
    },
    comprehensionMatrix: {
      groundedRepair: a.grounded_repair, armchairGap: a.armchair_gap,
      luckyPatch: a.lucky_patch, blindSpot: a.blind_spot, total: a.total,
    },
    survivalFunnel: {
      functional: C.functional_passed, concurrent: C.concurrent_given_func,
      crashRecovery: C.crash_given_func, joint: C.passed, total: C.total,
    },
    inconclusiveA2: reliability.a2_inconclusive,
  }
}
