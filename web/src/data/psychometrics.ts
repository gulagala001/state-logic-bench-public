/**
 * Runtime accessor for Active cohort psychometric audit data generated dynamically
 * by `scripts/sync_active_results.py` via `slb.stats.audit_cohort()` and bundled
 * into `activeResults.json` (with live SSE updates in dev/preview).
 */

export interface ModelPsychometrics {
  raschTheta: number
  /** Exact two-sided McNemar p-value against #1 leader, null for #1 itself. */
  vsLeaderP: number | null
  /** Discordant pair counts (leader wins : model wins) on the shared Active tasks. */
  vsLeaderPair: readonly number[] | null
  /** True iff exact McNemar p < 0.05 against #1. */
  significantBelowLeader: boolean
}

export interface ActiveCohortPsychometrics {
  models: number
  tasks: number
  leaderModel: string
  leaderEffort: string
  leaderPassed: number
  kr20Overall: number | null
  kr20ByTrack: {
    B: number | null
    A: number | null
    C: number | null
  }
  trackCorr: {
    BA: number | null
    BC: number | null
    AC: number | null
  }
  topTieCount: number
  tieBandMinPassed: number
  tieBandMinP: number | null
  firstSignificantBelowRank: number | null
  firstSignificantModel: string | null
  firstSignificantPassed: number | null
  firstSignificantP: number | null
  byModelEffort: Record<string, ModelPsychometrics>
}

export function getActivePsychometrics(
  audit: ActiveCohortPsychometrics | null | undefined,
  model: string,
  effort: string,
): ModelPsychometrics | null {
  return audit?.byModelEffort?.[`${model}@${effort}`] ?? null
}
