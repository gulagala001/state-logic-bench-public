import data from './modelCosts.json'
import type { BenchVersion, Lang, TrackFilter } from '../types'
import type { ModelUsage } from './activeResults'

interface Rate {
  input: number
  output: number
  cached: number
  write?: number
}

export interface Price {
  currency: 'USD' | 'CNY'
  basis: 'openai_standard' | 'bailian_beijing' | 'stepfun_preview'
  rates: Rate[]
  source: string
  fetched_at: string
  stale?: boolean
}

const catalog = data as {
  prices: Partial<Record<string, Price>>
  usage: Partial<Record<BenchVersion, Record<string, Record<TrackFilter, ModelUsage>>>>
  cny_to_usd?: { rate: number; date: string } | null
}

export function modelCost(model: string, version: BenchVersion, track: TrackFilter, activeUsage?: ModelUsage, activePrice?: Price) {
  const price = activePrice ?? catalog.prices[model]
  const usage = activeUsage ?? catalog.usage[version]?.[model]?.[track]
  const writes = usage?.cache_write_tokens ?? 0
  if (!price || !usage?.covered || (writes > 0 && price.rates.some((rate) => rate.write === undefined))) return null

  const unsplit = usage.codex_unsplit_tokens ?? 0
  // Calibrated from measured split Codex xhigh runs on Active 48 (gpt-5.6-sol, gpt-6-astra, gpt-6.1-sol):
  // ~65% uncached input, ~35% output, and ~95% prompt-cache hit rate (19x uncached input).
  const uncachedInput = unsplit * 0.65
  const estimatedOutput = unsplit * 0.35
  const amounts = price.rates.map(({ input, output, cached, write }) => (
      (usage.input_tokens + uncachedInput) * input
      + (usage.output_tokens + estimatedOutput) * output
      + (usage.cache_read_tokens + uncachedInput * 19) * cached
      + writes * ((write ?? input) - input)
    ) / 1_000_000)
  const exchange = catalog.cny_to_usd?.rate
  const usd = price.currency === 'USD' ? amounts : exchange ? amounts.map((value) => value * exchange) : null
  return {
    currency: price.currency,
    basis: price.basis,
    source: price.source,
    amounts,
    usd,
    covered: usage.covered,
    total: usage.total,
    estimatedUnsplit: unsplit > 0,
  }
}

export function formatCost(values: number[], currency: Price['currency'], lang: Lang) {
  const locale = lang === 'zh' ? 'zh-CN' : 'en-US'
  const min = Math.min(...values)
  const max = Math.max(...values)
  const numberOptions = { minimumFractionDigits: 2, maximumFractionDigits: 2 }
  const amount = new Intl.NumberFormat(locale, { ...numberOptions, style: 'currency', currency, currencyDisplay: 'narrowSymbol' })
  const start = amount.format(min)
  if (amount.format(max) === start) return start
  return `${start}–${new Intl.NumberFormat(locale, numberOptions).format(max)}`
}
