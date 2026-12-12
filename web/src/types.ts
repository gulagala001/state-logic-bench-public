export type TrackId = 'B' | 'C' | 'A2'
export type TrackFilter = 'all' | TrackId
export type BenchVersion = 'v2027.02.0-active' | 'v2027.02.0' | 'v2027.01.0-active' | 'v2027.01.0' | 'v2026.12.1' | 'v2026.12.0' | 'v2.0' | 'v1.1' | 'v1.0'
export type SnapshotView = 'full' | 'post_cutoff'
export type Lang = 'en' | 'zh'
export type RouteId = 'home' | 'data' | 'run' | 'blog'

export type TaskStatus = 'flagship' | 'frozen_public'

export type QuadrantId =
  | 'client_interaction'
  | 'business_collab_server'
  | 'system_tools_lang'
  | 'distributed_physical_control'

export interface TaskItem {
  order: number
  display_index: number
  task_id: string
  title: string
  title_zh?: string
  track: TrackId
  language?: string
  verification_mode: string
  quadrant: QuadrantId
  tier: 1 | 2 | 3
  wave: 0 | 1 | 2 | 3 | 4
  task_dir: string
  retired_reason: string | null
  a1_mode: 'exec_repro' | 'state_machine' | null
  family: string
  summary: string
  summary_zh?: string
  test_file: string
  branch: string
  status: TaskStatus
  pr_number: number | null
  pr_url: string | null
  upstream_repo?: string | null
  license?: string | null
  origin_date: string
}

export interface TaskBankData {
  generated_at_utc: string
  snapshot: string
  snapshot_sha256?: string
  snapshot_entries: number
  private_anchor_count: number
  repo: string
  total_tasks: number
  counts: {
    flagship: number
    frozen_public: number
    track_B: number
    track_C: number
    track_A2: number
  }
  tasks: TaskItem[]
}

export type ModelFamily = 'openai' | 'deepseek' | 'qwen' | 'glm' | 'anthropic' | 'google' | 'stepfun' | 'reference'

export interface TrackScore {
  passed: number
  total: number
  pct: number | null
  note?: string
  noteZh?: string
}

export interface LeaderboardEntry {
  id: string
  model: string
  activeRunKey?: string
  family: ModelFamily
  effort: string
  roleTag: string
  roleTagZh: string
  harness: string
  isolation: 'official_isolated_docker' | 'local_host_runner' | 'trusted_local_subprocess' | 'reference_oracle'
  official_eligible?: boolean
  version: BenchVersion
  isBestInFamily?: boolean
  /** Primary score percentage (0..100) for Full Snapshot */
  scoreFull: number
  /** Confidence interval half-width in percentage points (null for deterministic oracle / small pilot) */
  ciPct: number | null
  /** Post-Cutoff anti-contamination view percentage */
  scorePostCutoff: number
  /** Mean solve duration in seconds (for scatter X-axis) */
  avgSolveSeconds: number
  /** Mean total tokens per evaluated item (optional, for token efficiency scatter X-axis) */
  avgTokens?: number | null
  /** Cumulative total tokens across all evaluated items (optional) */
  totalTokens?: number | null
  /** Optional token breakdown note (e.g., input/output/cache) */
  tokenBreakdown?: string
  tokenBreakdownZh?: string
  /** Average verifier checks / gates exercised per task */
  avgGateDepth: number
  /** Tasks evaluated in this calibration/pilot slice */
  tasksEvaluated: number
  /** Transparent provenance scope label */
  scopeLabel: string
  scopeLabelZh: string
  /** Track-level scores */
  tracks: {
    B: TrackScore
    C: TrackScore
    A2: TrackScore
  }
  /** Highlight key diagnostic takeaway */
  diagnosticNote: string
  diagnosticNoteZh: string
}

export type CapabilityAxisId =
  | 'architecture'
  | 'debugging'
  | 'engineering'
  | 'reliability'
  | 'efficiency'

export type ProfileDatasetId = 'v2027.02.0-active' | 'v2027.01.0'

export interface CapabilityAxisMetric {
  /** Normalized 0..100 score for radar & horizontal comparison bars */
  score: number
  /** Exact objective numerator/denominator or raw telemetry label */
  rawEn: string
  rawZh: string
  /** Concise diagnostic explanation */
  detailEn: string
  detailZh: string
}

export interface ModelCapabilityProfile {
  id: string
  model: string
  family: ModelFamily
  /** Distinct stroke/accent token so same-family models remain visually separable on radar overlays */
  accentCss: string
  dashed?: boolean
  effort: string
  harness: string
  dataset: ProfileDatasetId
  overallPassed: number
  overallTotal: number
  overallPct: number
  archetypeEn: string
  archetypeZh: string
  axes: Record<CapabilityAxisId, CapabilityAxisMetric>
  comprehensionMatrix: {
    groundedRepair: number
    armchairGap: number
    luckyPatch: number
    blindSpot: number
    total: number
  }
  survivalFunnel: {
    functional: number
    concurrent: number
    crashRecovery: number
    joint: number
    total: number
  }
  reliabilityStats: {
    p2pZeroRegression: boolean
    p2pRegressionCount: number
    falseSafetyCount: number
    safetyBreachOrDropCount: number
    summaryEn: string
    summaryZh: string
  }
  economics: {
    effectiveSecPerPass: number
    effectiveTokensKPerPass: number
    meanWallSec: number
    sinkRatioLabelEn: string
    sinkRatioLabelZh: string
  }
  fitForEn: string
  fitForZh: string
  cautionEn: string
  cautionZh: string
}

export type SliceBoardId = 'language' | 'quadrant' | 'cutoff'

export interface SliceCell {
  passed: number
  total: number
  pct: number
}

export interface SliceRow {
  key: string
  labelEn: string
  labelZh: string
  taskCount: number
  scores: Partial<Record<string, SliceCell>>
}

export interface SliceBoard {
  id: SliceBoardId
  labelEn: string
  labelZh: string
  noteEn: string
  noteZh: string
  models: ReadonlyArray<{ id: string; label: string; family: ModelFamily; accentCss: string }>
  rows: ReadonlyArray<SliceRow>
}
